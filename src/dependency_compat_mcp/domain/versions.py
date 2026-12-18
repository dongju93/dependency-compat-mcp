"""Version-expression analysis, one function per ecosystem, never mixed.

03 forbids translating a range from one ecosystem's syntax into another's. The two
implementations below therefore stay separate and every entry point takes the
:class:`VersionScheme` tag that the value already carries; a scheme mismatch is answered
with ``None`` ("cannot be decided here") rather than a coerced comparison.

Besides "does this range admit that version", the decision procedure needs two shape
questions about a gate (03 step 5): is the upper bound closed, and where does the lower
bound sit? Both are answered structurally, from the parsed range, not by string matching.
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal, assert_never

import nodesemver
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from dependency_compat_mcp.domain.targets import (
    ExactVersion,
    Pep440Version,
    SemverVersion,
    VersionScheme,
)

__all__ = [
    "BoundedVersion",
    "RangePosition",
    "admits",
    "admitted_releases",
    "admitted_under_ceiling",
    "any_newer_semver",
    "bounded_above",
    "excluded_only_as_prerelease",
    "excludes_stated_python",
    "lower_bound",
    "newest_admitted",
    "newest_in_line",
    "newest_release",
    "parse_expression",
    "parse_semver_range",
    "parse_specifier_set",
    "position_outside",
    "precedes",
    "rejecting_clauses",
    "release_tuple",
    "valid_expression",
]

# PEP 440 operators that place a ceiling on the admitted set. `!=` never does; `~=` does
# (`~=2.2` means `>=2.2, ==2.*`); `==` with or without a `.*` suffix always does.
_PEP440_UPPER_OPS: Final[frozenset[str]] = frozenset({"<", "<=", "==", "===", "~="})
_PEP440_LOWER_OPS: Final[frozenset[str]] = frozenset({">", ">=", "==", "===", "~="})
# node-semver spells an exact match two ways - `1.20.1` parses to the empty operator and
# `=1.20.1` to `=` - and an exact match bounds the admitted set on *both* sides, exactly as
# PEP 440's `==` does above. Leaving them out made a pin, the strongest support statement a
# manifest can carry, read as an open ceiling.
#
# The unbounded `*`/`x`/`""` range is not in either set and must never be added: node-semver
# gives it the operator `None` against an ANY sentinel, which is what both readers below
# filter on to keep a wildcard unbounded in both directions.
_SEMVER_EXACT_OPS: Final[frozenset[str]] = frozenset({"", "="})
_SEMVER_UPPER_OPS: Final[frozenset[str]] = frozenset({"<", "<="}) | _SEMVER_EXACT_OPS
_SEMVER_LOWER_OPS: Final[frozenset[str]] = frozenset({">", ">="}) | _SEMVER_EXACT_OPS

# Where a version a range does not admit sits against it. `between` covers a gap inside a
# union (`^18.18.0 || ^20.9.0` and 19.x) as well as anything not plainly on one side.
type RangePosition = Literal["below", "above", "between"]


@dataclass(frozen=True, slots=True)
class BoundedVersion:
    """The lowest release a gate admits, kept in its own scheme.

    Only used for the staleness check in 03 step 5, so it stores just enough to compare
    against a runtime release table entry.
    """

    expression: str
    scheme: VersionScheme
    release: tuple[int, ...]


def valid_expression(expression: str, scheme: VersionScheme) -> bool:
    """Return whether ``expression`` parses as a range in ``scheme``."""
    return parse_expression(expression, scheme) is not None


def parse_specifier_set(expression: str) -> SpecifierSet | None:
    """Parse a PEP 440 specifier set, or ``None`` when it is not one."""
    try:
        return SpecifierSet(expression)
    except InvalidSpecifier:
        return None


def parse_semver_range(expression: str) -> nodesemver.Range | None:
    """Parse an npm SemVer range, or ``None`` when it is not one."""
    try:
        return nodesemver.make_range(expression, loose=False)
    except Exception:
        return None


def parse_expression(
    expression: str, scheme: VersionScheme
) -> SpecifierSet | nodesemver.Range | None:
    """Dispatch to the parser for ``scheme``.

    Each scheme has its own precisely typed parser above; this exists for callers that
    only need "does it parse". Callers that go on to *use* the parsed value take the
    scheme-specific function, so no one has to re-narrow a union.
    """
    match scheme:
        case "pep440":
            return parse_specifier_set(expression)
        case "semver":
            return parse_semver_range(expression)
        case _:
            assert_never(scheme)


def admits(
    expression: str, scheme: VersionScheme, version: ExactVersion
) -> bool | None:
    """Does ``expression`` admit ``version``?

    Returns ``None`` when the two sides do not share a scheme or the expression does not
    parse - the caller turns that into ``indeterminate`` instead of guessing a side.
    """
    match (scheme, version):
        case ("pep440", Pep440Version(parsed=parsed)):
            specifier = parse_specifier_set(expression)
            if specifier is None:
                return None
            # `prereleases=True` matches what installers do for an explicitly named
            # release: the caller asked about this exact version, including a pre-release.
            return specifier.contains(parsed, prereleases=True)
        case ("semver", SemverVersion(raw=raw)):
            if parse_semver_range(expression) is None:
                return None
            # npm's own default: a pre-release only satisfies a range that names one with
            # the same [major, minor, patch]. Not overridden here.
            return bool(nodesemver.satisfies(raw, expression, loose=False))
        case _:
            return None


def excludes_stated_python(
    requires_python: str, environment: Mapping[str, str]
) -> bool | None:
    """Does ``Requires-Python`` rule out the interpreter an install environment states?

    pip compares the field with ``sys.version_info[:3]``, so a stated
    ``python_full_version`` answers exactly once reduced to its three-part release
    (``3.12.0rc1`` and ``3.14.0+`` are checked as ``3.12.0`` and ``3.14.0``). A
    ``python_version`` alone names a line, ``3.12``, and answers only when every clause
    treats the whole line alike: ``>=3.10,<3.13`` does, ``>3.12`` (admits 3.12.1, not
    3.12.0) and ``!=3.12.1`` do not. ``None`` when nothing is stated, the field does
    not parse, or the line is split.
    """
    specifier = parse_specifier_set(requires_python)
    if specifier is None:
        return None
    full = environment.get("python_full_version")
    if full is not None:
        try:
            parsed = Version(f"{full}local" if full.endswith("+") else full)
        except InvalidVersion:
            return None
        # pip checks `sys.version_info[:3]`, so 3.12.0rc1 and 3.14.0+ count as their
        # plain release: a pre-release or local suffix never reaches the comparison.
        release = ".".join(str(part) for part in (*parsed.release, 0, 0)[:3])
        return not specifier.contains(Version(release), prereleases=True)
    line = environment.get("python_version")
    if line is None:
        return None
    try:
        major, minor = (int(part) for part in line.split("."))
    except ValueError:
        return None
    for clause in specifier:
        if clause.operator == "===":
            return None
        wildcard = clause.version.endswith(".*")
        try:
            bound = Version(clause.version.removesuffix(".*"))
        except InvalidVersion:
            return None
        if (*bound.release, 0)[:2] != (major, minor):
            continue
        # Within the line, only a two-part `>=`, `<`, `~=` or `X.Y.*` draws the same
        # line for every patch release; `==3.12.1.*` or `>3.12` splits it.
        uniform = len(bound.release) == 2 and (
            wildcard or clause.operator in (">=", "<", "~=")
        )
        if not uniform:
            return None
    return not specifier.contains(Version(f"{major}.{minor}.0"), prereleases=True)


def rejecting_clauses(
    expression: str, scheme: VersionScheme, version: ExactVersion
) -> tuple[str, ...]:
    """The clauses of a PEP 440 specifier set that ``version`` fails, in printed order.

    fastapi 0.115.0 requires ``pydantic!=1.8,!=1.8.1,!=2.0.0,!=2.0.1,!=2.1.0,<3.0.0,
    >=1.7.4``; pydantic 2.1.0 fails ``!=2.1.0`` alone, which the whole set does not show at a
    glance. Each clause is tested the way :func:`admits` tests the set, pre-releases
    included, and they come sorted as ``str(SpecifierSet)`` prints them. Empty for an npm range, whose ``||`` branches have no single failing clause,
    for an expression that does not parse, and for a version the set admits.
    """
    match (scheme, version):
        case ("pep440", Pep440Version(parsed=parsed)):
            specifier = parse_specifier_set(expression)
            if specifier is None:
                return ()
            return tuple(
                sorted(
                    str(clause)
                    for clause in specifier
                    if not clause.contains(parsed, prereleases=True)
                )
            )
        case _:
            return ()


def excluded_only_as_prerelease(
    expression: str, scheme: VersionScheme, version: ExactVersion
) -> bool:
    """Does an npm range reject ``version`` only because it is a pre-release?

    npm matches a pre-release against a range only when the range names a pre-release
    of the same ``[major, minor, patch]``, so ``>=1.0.0`` rejects ``2.0.0-beta.1`` even
    though the number sits inside it. True exactly when that rule is the whole reason:
    the range rejects the release, yet one branch of it holds both the pre-release by
    plain ordering and the ``major.minor.patch`` release it leads up to.

    Requiring the release as well keeps the answer narrow where npm's own opt-in
    (``includePrerelease``) widens bounds to ``-0``: ``2.0.0-rc.1`` is not reported as
    inside ``^1.0.0`` or ``<2.0.0``, and ``19.0.0-rc.1`` is not inside ``^19.0.0``,
    because it precedes ``19.0.0``. ``nodesemver``'s own ``include_prerelease`` flag is
    not used: it admits ``6.0.0-beta.10`` for ``>=6.0.0``, which npm does not. PEP 440
    already reads an explicitly named pre-release as admitted, so only the SemVer scheme
    can answer True.
    """
    if scheme != "semver" or not isinstance(version, SemverVersion):
        return False
    parsed = version.parsed
    if not parsed.prerelease:
        return False
    semver_range = parse_semver_range(expression)
    if semver_range is None or admits(expression, scheme, version) is not False:
        return False
    release = nodesemver.make_semver(
        f"{parsed.major}.{parsed.minor}.{parsed.patch}", loose=False
    )
    return any(
        all(
            comparator.test(parsed) and comparator.test(release)
            for comparator in branch
        )
        for branch in semver_range.set
    )


def bounded_above(expression: str, scheme: VersionScheme) -> bool | None:
    """Is the admitted set closed above?

    An open ceiling is what makes 03 step 5 refuse to read "installs" as "supported": a
    ``>=3.10`` written before 3.14 existed cannot be a statement about 3.14.
    """
    match scheme:
        case "pep440":
            specifier = parse_specifier_set(expression)
            if specifier is None:
                return None
            # A PEP 440 specifier set is a pure conjunction: one ceiling bounds the whole set.
            return any(spec.operator in _PEP440_UPPER_OPS for spec in specifier)
        case "semver":
            parsed = parse_semver_range(expression)
            if parsed is None:
                return None
            # A SemVer range is a union of conjunctions; the union is bounded only if
            # *every* branch is.
            return all(
                any(
                    comparator.operator in _SEMVER_UPPER_OPS
                    for comparator in branch
                    if comparator.operator is not None
                )
                for branch in parsed.set
            )
        case _:
            assert_never(scheme)


def admitted_under_ceiling(
    expression: str, scheme: VersionScheme, version: ExactVersion
) -> bool | None:
    """Does a part of ``expression`` that is closed above admit ``version``?

    :func:`bounded_above` asks this of the whole range, which is right for a PEP 440
    conjunction but too coarse for an npm union: in ``^18.0.0 || >=20.0.0`` the author
    named where 18.x support stops even though the union as a whole is open, so 18.20.4
    is covered by a closed range and 22.11.0 only by the open one. ``None`` means the
    expression or the scheme pairing could not be read, exactly as in :func:`admits`.
    """
    admitted = admits(expression, scheme, version)
    if not admitted:
        return admitted
    match scheme:
        case "pep440":
            return bounded_above(expression, scheme)
        case "semver":
            parsed = parse_semver_range(expression)
            if parsed is None or not isinstance(version, SemverVersion):
                return None
            return any(
                nodesemver.test_set(branch, version.parsed)
                and any(
                    comparator.operator in _SEMVER_UPPER_OPS
                    for comparator in branch
                    if comparator.operator is not None
                )
                for branch in parsed.set
            )
        case _:
            assert_never(scheme)


def lower_bound(expression: str, scheme: VersionScheme) -> BoundedVersion | None:
    """The lowest release ``expression`` admits, or ``None`` when it has no floor."""
    match scheme:
        case "pep440":
            specifier = parse_specifier_set(expression)
            if specifier is None:
                return None
            floors = [
                _pep440_release(spec.version)
                for spec in specifier
                if spec.operator in _PEP440_LOWER_OPS
            ]
            usable = [floor for floor in floors if floor is not None]
            if not usable:
                return None
            return BoundedVersion(
                expression=expression, scheme="pep440", release=max(usable)
            )
        case "semver":
            parsed = parse_semver_range(expression)
            if parsed is None:
                return None
            branch_floors: list[tuple[int, ...]] = []
            for branch in parsed.set:
                floors = [
                    floor
                    for comparator in branch
                    if comparator.operator in _SEMVER_LOWER_OPS
                    and (floor := _semver_release(comparator.semver)) is not None
                ]
                if not floors:
                    # One unbounded branch leaves the union unbounded below.
                    return None
                branch_floors.append(max(floors))
            if not branch_floors:
                return None
            return BoundedVersion(
                expression=expression, scheme="semver", release=min(branch_floors)
            )
        case _:
            assert_never(scheme)


def any_newer_semver(candidates: Iterable[str], version: SemverVersion) -> bool:
    """Does any of ``candidates`` name a SemVer release later than ``version``?

    Pre-releases count: a newer release is one a caller can ask about by its exact
    version, whatever dist-tag points at it. A candidate that is not valid SemVer is
    skipped rather than guessed at.
    """
    for candidate in candidates:
        try:
            if nodesemver.gt(candidate, version.raw, loose=False):
                return True
        except ValueError, TypeError:
            continue
    return False


def newest_in_line(
    candidates: Iterable[str], version: ExactVersion
) -> tuple[str, str] | None:
    """The newest final release sharing ``version``'s release line, and that line's label.

    The line is the major and minor numbers first (``5.1.x``) and, when no final release
    has them, the major number alone (``5.x``). Pre-releases, dev releases and the
    version itself are never offered: the point is a release a caller can pin instead
    of one that does not exist. A candidate that does not parse under ``version``'s
    scheme is skipped rather than guessed at, and ``None`` means no line has a release.
    """
    wanted, prefix, finals = _final_releases(candidates, version)
    for width in (2, 1):
        line = [final for final in finals if final[0][:width] == wanted[:width]]
        if line:
            newest = max(line, key=lambda final: final[1])
            label = prefix + ".".join(str(part) for part in wanted[:width]) + ".x"
            return label, newest[2]
    return None


def newest_release(candidates: Iterable[str], version: ExactVersion) -> str | None:
    """The newest final release among ``candidates``, by ``version``'s scheme.

    The same filter as :func:`newest_in_line`, with no line: a runtime index has no
    ``latest`` tag of its own, so its newest final release is the one to name.
    """
    _, _, finals = _final_releases(candidates, version)
    return max(finals, key=lambda final: final[1])[2] if finals else None


def newest_admitted(
    candidates: Iterable[str] | Mapping[str, datetime],
    version: ExactVersion,
    ranges: Sequence[tuple[str, VersionScheme]],
    *,
    published_by: datetime | None = None,
    released_at: Mapping[str, datetime] | None = None,
) -> str | None:
    """The newest release :func:`admitted_releases` yields, or ``None``."""
    first = next(
        admitted_releases(
            candidates,
            version,
            ranges,
            published_by=published_by,
            released_at=released_at,
        ),
        None,
    )
    return None if first is None else first[0]


def admitted_releases(
    candidates: Iterable[str] | Mapping[str, datetime],
    version: ExactVersion,
    ranges: Sequence[tuple[str, VersionScheme]],
    *,
    published_by: datetime | None = None,
    released_at: Mapping[str, datetime] | None = None,
) -> Iterator[tuple[str, ExactVersion]]:
    """Final releases among ``candidates`` that every one of ``ranges`` covers, newest first.

    The same filter as :func:`newest_in_line`, across epochs. A release is taken the way
    the decision procedure would call it supported: every range admits it, and either a
    part closed above admits it or it was out by ``published_by``, when the declaring
    release was published. ``candidates`` carries each release's publication instant
    where the list has one, or ``released_at`` dates them by their normalised version
    (``str(Version(...))`` on PyPI); without a date, or without ``published_by``, only a
    closed part settles it. A range that cannot be compared covers nothing, so a pointer
    is never named on a reading the server could not make. Each release comes with its
    spelling in ``candidates`` and as an exact version of ``version``'s scheme.
    """
    if not ranges:
        return
    dates = candidates if isinstance(candidates, Mapping) else {}
    # Any epoch: a range is not a release line, and `>=1,<2!0` admits `1!1.0`.
    _, _, finals = _final_releases(candidates, version, any_epoch=True)
    for _, _, spelled in sorted(finals, key=lambda final: final[1], reverse=True):
        exact = _exact(spelled, version)
        if exact is None:
            continue
        released = dates.get(spelled)
        if released is None and released_at is not None:
            released = released_at.get(exact.raw)
        out_in_time = (
            published_by is not None
            and released is not None
            and released <= published_by
        )
        if all(
            admits(expression, scheme, exact) is True for expression, scheme in ranges
        ) and (
            out_in_time
            or any(
                admitted_under_ceiling(expression, scheme, exact) is True
                for expression, scheme in ranges
            )
        ):
            yield spelled, exact


def _exact(spelled: str, like: ExactVersion) -> ExactVersion | None:
    """``spelled`` as an exact release of ``like``'s scheme, or ``None``."""
    match like:
        case Pep440Version():
            try:
                parsed = Version(spelled)
            except InvalidVersion:
                return None
            return Pep440Version(raw=str(parsed), parsed=parsed)
        case SemverVersion():
            try:
                semver = nodesemver.make_semver(spelled, loose=False)
            except ValueError, TypeError:
                return None
            return SemverVersion(raw=spelled, parsed=semver)
        case _:
            assert_never(like)


type _Final = tuple[tuple[int, ...], Version | tuple[int, ...], str]


def _final_releases(
    candidates: Iterable[str], version: ExactVersion, *, any_epoch: bool = False
) -> tuple[tuple[int, ...], str, list[_Final]]:
    """``version``'s release numbers and epoch prefix, and every other final candidate.

    Each final is its release numbers, its sort key and its spelling as published.
    """
    finals: list[_Final] = []
    match version:
        case Pep440Version(parsed=parsed):
            wanted = _padded(parsed.release)
            prefix = "" if parsed.epoch == 0 else f"{parsed.epoch}!"
            for candidate in candidates:
                try:
                    pep440 = Version(candidate)
                except InvalidVersion:
                    continue
                if (
                    pep440.is_prerelease
                    or pep440.is_devrelease
                    or (not any_epoch and pep440.epoch != parsed.epoch)
                    or pep440 == parsed
                ):
                    continue
                finals.append((_padded(pep440.release), pep440, candidate))
        case SemverVersion(parsed=parsed):
            wanted = (parsed.major, parsed.minor, parsed.patch)
            prefix = ""
            for candidate in candidates:
                try:
                    semver = nodesemver.make_semver(candidate, loose=False)
                except ValueError, TypeError:
                    continue
                if semver.prerelease or candidate == version.raw:
                    continue
                release = (semver.major, semver.minor, semver.patch)
                finals.append((release, release, candidate))
        case _:
            assert_never(version)
    return wanted, prefix, finals


def _padded(release: tuple[int, ...]) -> tuple[int, ...]:
    """A PEP 440 release padded to three numbers, so ``5.1`` and ``5.1.0`` share a line."""
    return (*release, 0, 0)[: max(3, len(release))]


def precedes(earlier: ExactVersion, later: ExactVersion) -> bool:
    """Whether ``earlier`` orders before ``later`` under their scheme's own rules.

    Two versions of different schemes are never ordered, and answer ``False``.
    """
    match earlier, later:
        case Pep440Version(parsed=first), Pep440Version(parsed=second):
            return first < second
        case SemverVersion(raw=first), SemverVersion(raw=second):
            return nodesemver.lt(first, second, loose=False)
        case _:
            return False


def release_tuple(version: ExactVersion) -> tuple[int, ...]:
    """The numeric release segment, used only to compare against a runtime release table."""
    match version:
        case Pep440Version(parsed=parsed):
            return parsed.release
        case SemverVersion(parsed=parsed):
            return (parsed.major, parsed.minor, parsed.patch)
        case _:
            assert_never(version)


def _semver_release(semver: object) -> tuple[int, int, int] | None:
    """The numeric release of a comparator's version, or ``None`` for the ANY sentinel.

    node-semver represents an unbounded comparator (``*``) with a sentinel object rather
    than a version, so the fields have to be probed instead of assumed.
    """
    major = getattr(semver, "major", None)
    minor = getattr(semver, "minor", None)
    patch = getattr(semver, "patch", None)
    if isinstance(major, int) and isinstance(minor, int) and isinstance(patch, int):
        return (major, minor, patch)
    return None


def _pep440_release(raw: str) -> tuple[int, ...] | None:
    try:
        return Version(raw.rstrip(".*")).release
    except InvalidVersion:
        return None


def _semver_side(
    branch: Sequence[nodesemver.Comparator], raw: str
) -> Literal["below", "above"] | None:
    """Which side of one ``||`` branch ``raw`` falls on, if it misses on one side only.

    A branch is a conjunction, so missing a single lower comparator puts the version
    below the branch and missing a single upper one puts it above. An exact comparator
    bounds both sides, so it is read by comparing the two versions directly.
    """
    below = above = False
    for comparator in branch:
        operator = comparator.operator
        if operator is None or comparator.test(raw):
            continue
        bound = str(comparator.semver)
        if operator in _SEMVER_EXACT_OPS:
            below = below or nodesemver.lt(raw, bound, loose=False)
            above = above or nodesemver.gt(raw, bound, loose=False)
        elif operator in (">", ">="):
            below = True
        elif operator in ("<", "<="):
            above = True
    if below == above:
        return None
    return "below" if below else "above"


def position_outside(
    expression: str, scheme: VersionScheme, version: ExactVersion
) -> RangePosition | None:
    """Where ``version`` sits against an npm range that does not admit it.

    ``below`` means it is older than every branch of the range, ``above`` newer than
    every branch, and ``between`` anything else. ``None`` when the range admits the
    version, cannot be read, or is not npm SemVer. A pre-release is left out because
    npm excludes it from most ranges by a rule about pre-release tags, not by position,
    so reporting a side for it would misstate why it was not admitted.
    """
    if scheme != "semver" or not isinstance(version, SemverVersion):
        return None
    if version.parsed.prerelease:
        return None
    parsed = parse_semver_range(expression)
    if parsed is None or admits(expression, scheme, version) is not False:
        return None
    sides = {_semver_side(branch, version.raw) for branch in parsed.set}
    if sides == {"below"}:
        return "below"
    if sides == {"above"}:
        return "above"
    return "between"
