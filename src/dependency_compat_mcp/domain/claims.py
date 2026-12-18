"""Claims, evidence and release facts: the normalised input of the decision procedure.

Every value here is produced by an adapter that has already finished parsing raw JSON, so
the decision procedure in :mod:`dependency_compat_mcp.domain.evaluate` never sees a
``dict``, an HTTP response, or an unvalidated string.

Three splits in this module exist to make a wrong response unrepresentable rather than
merely unlikely:

* :class:`InstallationGate` / :class:`CompatibilityStatement` / :class:`Corroboration` are
  the three evidence tiers of 03. A tier-C value has no ``stance`` field at all, so it
  cannot be made to argue for ``unsupported``.
* :class:`VersionConstraintEvidence` / :class:`NarrativeEvidence` keep "carries no
  constraint" distinct from "carries an empty constraint".
* :class:`EolPublished` / :class:`EolUnpublished` / :class:`EolNotApplicable` /
  :class:`EolUnavailable` keep the four reasons an end-of-life date can be absent apart.
  A bare ``datetime | None`` would let "upstream has announced no date", "this counterpart
  has no support lifecycle at all" and "the lifecycle source could not be read" collapse
  into one value, and the last of those must never be able to pass for the first two.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Final, Literal, assert_never

from packaging.markers import InvalidMarker, Marker
from packaging.utils import canonicalize_name

from dependency_compat_mcp.domain.targets import (
    Target,
    TargetId,
    VersionScheme,
    name_of,
    namespace_of,
    version_of,
)
from dependency_compat_mcp.domain.versions import BoundedVersion

__all__ = [
    "SOURCE_IDS",
    "Claim",
    "CompatibilityStatement",
    "Corroboration",
    "DeprecatedInfo",
    "EolNotApplicable",
    "EolPublished",
    "EolStatus",
    "EolUnavailable",
    "EolUnpublished",
    "Evidence",
    "EvidenceId",
    "Fetched",
    "InstallationGate",
    "LookupRole",
    "MarkerCondition",
    "MarkerDecidability",
    "NarrativeEvidence",
    "ReleaseFacts",
    "SourceCheck",
    "SourceId",
    "SourceType",
    "Tier",
    "VersionConstraintEvidence",
    "YankedInfo",
    "analyse_marker",
    "covers_every_python_version",
    "evidence_sort_key",
    "official_day",
    "settle_marker",
]

type EvidenceId = str
type Tier = Literal["A", "B", "C"]
type SourceType = Literal[
    "registry_metadata",
    "registry_classifier",
    "official_release_index",
    "official_release_cycle",
]
type SourceId = Literal[
    "pypi_json",
    "pypi_core_metadata",
    "npm_registry",
    "npm_publish_time",
    "pypi_latest",
    "pypi_project_status",
    "pypi_release_time",
    "npm_latest",
    "python_release_index",
    "python_release_cycle",
    "node_release_index",
    "node_release_schedule",
]
type LookupOutcome = Literal["ok", "not_found", "failed", "skipped"]
# Which side of the resolved relation a lookup was made for. `get_compatibility_context`
# has one target and reads its declarations, so that target is `declaring` there too.
type LookupRole = Literal["declaring", "declared_about"]

_ROLE_ORDER: Final[dict[str, int]] = {"declaring": 0, "declared_about": 1}

SOURCE_IDS: Final[tuple[SourceId, ...]] = (
    "pypi_json",
    "pypi_core_metadata",
    "npm_registry",
    "npm_publish_time",
    "pypi_latest",
    "pypi_project_status",
    "pypi_release_time",
    "npm_latest",
    "python_release_index",
    "python_release_cycle",
    "node_release_index",
    "node_release_schedule",
)

_TIER_ORDER: Final[dict[str, int]] = {"A": 0, "B": 1, "C": 2}


# --------------------------------------------------------------------------------------
# Environment markers
# --------------------------------------------------------------------------------------

type MarkerDecidability = Literal[
    "always_true", "always_false", "environment_dependent", "extra_guarded"
]

# Every environment variable PEP 508 defines. The list is closed, which is what makes the
# soundness argument below work.
_MARKER_VARIABLES: Final[frozenset[str]] = frozenset(
    {
        "os_name",
        "sys_platform",
        "platform_machine",
        "platform_python_implementation",
        "platform_release",
        "platform_system",
        "platform_version",
        "python_version",
        "python_full_version",
        "implementation_name",
        "implementation_version",
        "extra",
    }
)

# String literals are stripped before looking for variable names, so a marker comparing
# against the *word* "extra" (`sys_platform == "extra"`) is not mistaken for an extra guard.
_STRING_LITERAL_RE: Final = re.compile(r"'[^']*'|\"[^\"]*\"")
_EXTRA_TOKEN_RE: Final = re.compile(r"\bextra\b")
_VARIABLE_RE: Final = re.compile(
    r"\b(" + "|".join(sorted(_MARKER_VARIABLES, key=len, reverse=True)) + r")\b"
)


@dataclass(frozen=True, slots=True)
class MarkerCondition:
    """A PEP 508 marker, how far it can be decided, and what it depends on.

    ``variables`` is carried rather than re-derived downstream: the response tells the
    caller *which* environment facts would settle the marker, and re-parsing the
    expression at the contract boundary would let the two answers drift apart.
    """

    expression: str
    decidability: MarkerDecidability
    variables: tuple[str, ...] = ()


def analyse_marker(expression: str) -> MarkerCondition:
    """Classify a marker as decided, undecidable, or guarded by an extra.

    A marker is called decided **only when it names no environment variable at all**. That
    is deliberately conservative, and the conservatism is the point.

    An earlier version sampled a grid of representative environments and called a marker
    decided when every sample agreed. That is unsound: the variables have open domains, so
    a marker naming a value outside the sample - ``python_version >= "3.15"``,
    ``sys_platform == "freebsd"``, ``platform_machine == "riscv64"`` - looked like a
    contradiction and its claim was dropped. Dropping a conditional dependency that really
    would apply makes the verdict *stronger* than the evidence, which is the one direction
    this server must never fail in. It would also have decayed on a schedule, as each new
    Python release moved past the sampled ceiling.

    The cost is that near-tautologies such as ``python_version >= "3.0"`` now come back
    ``environment_dependent`` and their claims become ``indeterminate``. 03 already treats
    that as the correct answer: the server is never given the environment that would settle
    a marker, and guessing wrong is invisible to the caller.
    """
    literal_free = _STRING_LITERAL_RE.sub("", expression)
    variables = tuple(sorted(set(_VARIABLE_RE.findall(literal_free))))
    if _EXTRA_TOKEN_RE.search(literal_free):
        # An extra-guarded dependency is not part of a default install, so it is never
        # treated as present.
        return MarkerCondition(
            expression=expression, decidability="extra_guarded", variables=variables
        )
    try:
        marker = Marker(expression)
    except InvalidMarker:
        return MarkerCondition(
            expression=expression,
            decidability="environment_dependent",
            variables=variables,
        )

    if variables:
        return MarkerCondition(
            expression=expression,
            decidability="environment_dependent",
            variables=variables,
        )

    # No variables left: the expression is constant, so one evaluation settles it.
    try:
        decided = marker.evaluate({})
    except Exception:
        return MarkerCondition(
            expression=expression, decidability="environment_dependent"
        )
    return MarkerCondition(
        expression=expression,
        decidability="always_true" if decided else "always_false",
    )


def settle_marker(
    condition: MarkerCondition,
    *,
    extras: frozenset[str] | None,
    environment: Mapping[str, str],
) -> MarkerCondition:
    """Settle what the caller stated about the install in an undecided marker.

    ``extras`` is the selection the install makes (``None``: not stated) and
    ``environment`` the PEP 508 values the caller gave, such as ``python_version``. pip
    applies a requirement when its marker holds for the base install (``extra == ""``) or
    for any selected extra, so that is the question asked. Each comparison on a stated
    value becomes a constant - evaluated by packaging itself, on that one comparison, so
    version and string semantics are pip's - and every other comparison stays unknown;
    ``and``/``or`` combine the three values as Kleene logic does. The marker is decided
    only where that leaves no unknown: true makes the requirement part of the install,
    false removes it. Otherwise it keeps its kind, narrowed to the variables still open.

    A marker whose shape this does not recognise is returned unchanged: an unsettled
    answer is weaker, never stronger, than the evidence.
    """
    if condition.decidability not in ("extra_guarded", "environment_dependent"):
        return condition
    stated = set(environment)
    if extras is not None:
        stated.add("extra")
    if not stated & set(condition.variables):
        return condition
    try:
        tree = Marker(condition.expression)._markers
        # packaging keeps the parsed tree only in this attribute. Reading it is the one
        # way to settle some variables while leaving the rest open; Marker.evaluate would
        # fill every other variable from the interpreter this server happens to run on.
        choices: tuple[str | None, ...] = (
            ("", *sorted(extras)) if extras is not None else (None,)
        )
        outcome = _any_of(
            _evaluate_marker(tree, extra, environment) for extra in choices
        )
    except InvalidMarker, _UnrecognisedMarker:
        return condition
    if outcome is not None:
        return MarkerCondition(
            expression=condition.expression,
            decidability="always_true" if outcome else "always_false",
        )
    still_open = tuple(
        variable
        for variable in condition.variables
        if variable not in environment
        and not (variable == "extra" and extras is not None)
    )
    return MarkerCondition(
        expression=condition.expression,
        decidability="extra_guarded"
        if "extra" in still_open
        else "environment_dependent",
        variables=still_open,
    )


class _UnrecognisedMarker(Exception):
    """The parsed marker has a shape :func:`settle_marker` does not read."""


def _any_of(values: Iterable[bool | None]) -> bool | None:
    result: bool | None = False
    for value in values:
        if value is True:
            return True
        if value is None:
            result = None
    return result


def _all_of(values: Iterable[bool | None]) -> bool | None:
    result: bool | None = True
    for value in values:
        if value is False:
            return False
        if value is None:
            result = None
    return result


def _evaluate_marker(
    tree: object, extra: str | None, environment: Mapping[str, str]
) -> bool | None:
    """One marker tree under one extra: ``or`` of ``and``-groups, as packaging reads it."""
    if not isinstance(tree, list):
        raise _UnrecognisedMarker
    groups: list[list[bool | None]] = [[]]
    for item in tree:
        if item == "or":
            groups.append([])
        elif item == "and":
            continue
        elif isinstance(item, list):
            groups[-1].append(_evaluate_marker(item, extra, environment))
        elif isinstance(item, tuple) and len(item) == 3:
            groups[-1].append(_compare(*item, extra=extra, environment=environment))
        else:
            raise _UnrecognisedMarker
    return _any_of(_all_of(group) for group in groups)


def _compare(
    lhs: object,
    op: object,
    rhs: object,
    *,
    extra: str | None,
    environment: Mapping[str, str],
) -> bool | None:
    """One comparison as a constant where its variable is stated, else unknown."""
    names = (type(lhs).__name__, type(rhs).__name__)
    if names == ("Variable", "Value"):
        variable, value = lhs, rhs
    elif names == ("Value", "Variable"):
        variable, value = rhs, lhs
    elif "Variable" in names:
        return None
    else:
        raise _UnrecognisedMarker
    name = getattr(variable, "value", None)
    operator = getattr(op, "value", None)
    if name == "extra":
        if extra is None or operator not in ("==", "!="):
            return None
        wanted = canonicalize_name(str(getattr(value, "value", "")))
        matches = canonicalize_name(extra) == wanted if extra else wanted == ""
        return matches if operator == "==" else not matches
    if not isinstance(name, str) or name not in environment:
        return None
    try:
        parts = [getattr(part, "serialize", None) for part in (lhs, op, rhs)]
        if not all(callable(serialize) for serialize in parts):
            raise _UnrecognisedMarker
        single = Marker(
            " ".join(str(serialize()) for serialize in parts if callable(serialize))
        )
        return single.evaluate({name: environment[name]})
    except Exception:
        # A value packaging cannot compare this way (a version operator on a value that
        # is not a version) leaves the comparison as open as an unstated one.
        return None


# A marker this module can reason about exactly: comparisons of `python_version` against
# `"X.Y"` literals with the six ordered operators, joined by `and`, `or` and parentheses.
# Anything else - another variable, `~=`, `===`, `in`, a wildcard, a three-part literal -
# is outside the argument below and is left undecided.
_PYTHON_VERSION_TOKEN_RE: Final = re.compile(
    r"\s+|\(|\)|\band\b|\bor\b|\bpython_version\b|<=|>=|==|!=|<|>"
    r"|'(?P<single>[^']*)'|\"(?P<double>[^\"]*)\""
)
_MINOR_LITERAL_RE: Final = re.compile(r"(\d+)\.(\d+)")
_ORDERED_OPERATORS: Final = frozenset({"<", "<=", ">", ">=", "==", "!="})


def _python_version_literals(expression: str) -> list[tuple[int, int]] | None:
    """The `"X.Y"` literals of a `python_version`-only marker, or ``None`` if it is not one.

    Besides the tokens, the shape is checked: every comparison has to set `python_version`
    against one literal. A comparison of two literals (`"1.0" < "2.0"`) parses as a marker
    but is not a statement about the environment, and packaging cannot evaluate it.
    """
    kinds: list[str] = []
    literals: list[tuple[int, int]] = []
    position = 0
    while position < len(expression):
        token = _PYTHON_VERSION_TOKEN_RE.match(expression, position)
        if token is None:
            return None
        position = token.end()
        text = token.group()
        literal = token.group("single")
        if literal is None:
            literal = token.group("double")
        if literal is not None:
            parsed = _MINOR_LITERAL_RE.fullmatch(literal)
            if parsed is None:
                return None
            literals.append((int(parsed.group(1)), int(parsed.group(2))))
            kinds.append("literal")
        elif text == "python_version":
            kinds.append("variable")
        elif text in _ORDERED_OPERATORS:
            kinds.append("operator")
        elif not text.isspace():
            kinds.append(text)
    operands = ("variable", "literal")
    for index, kind in enumerate(kinds):
        if kind == "operator":
            if not 0 < index < len(kinds) - 1:
                return None
            if {kinds[index - 1], kinds[index + 1]} != set(operands):
                return None
        elif kind in operands:
            before = kinds[index - 1] if index > 0 else None
            after = kinds[index + 1] if index < len(kinds) - 1 else None
            if "operator" not in (before, after):
                return None
    return literals


def _representative_minors(
    literals: Sequence[tuple[int, int]],
) -> tuple[tuple[int, int], ...]:
    """One `python_version` value from every interval the literals cut the domain into.

    With only ordered comparisons against these literals, a marker's truth value can change
    only at a literal, so it is constant on each literal and on each open interval between
    neighbouring literals (and below the lowest and above the highest). Each candidate
    below lands in such an interval, and every non-empty interval receives one: the value
    just above a literal is the next minor of the same major, and the value just below is
    the previous minor or, at a major's first minor, a minor of the previous major that is
    larger than any real one. Evaluating at these points is therefore exhaustive over every
    `python_version` that exists or ever will, which is what a sample grid could not be.
    """
    candidates: set[tuple[int, int]] = set()
    for major, minor in literals:
        candidates.add((major, minor))
        candidates.add((major, minor + 1))
        if minor > 0:
            candidates.add((major, minor - 1))
        elif major > 0:
            candidates.add((major - 1, 999))
    return tuple(sorted(candidates))


def covers_every_python_version(conditions: Sequence[MarkerCondition]) -> bool:
    """Whether, for every possible `python_version`, at least one condition holds.

    Only conditions made of `python_version` comparisons against `"X.Y"` literals qualify;
    one condition of any other shape makes the answer ``False``, which is the conservative
    direction. The answer is exact, not sampled: see :func:`_representative_minors`.
    """
    markers: list[Marker] = []
    literals: list[tuple[int, int]] = []
    for condition in conditions:
        if condition.decidability != "environment_dependent":
            return False
        found = _python_version_literals(condition.expression)
        if not found:
            return False
        try:
            markers.append(Marker(condition.expression))
        except InvalidMarker:
            return False
        literals.extend(found)
    if not markers:
        return False
    for major, minor in _representative_minors(literals):
        environment = {"python_version": f"{major}.{minor}"}
        try:
            holds = any(marker.evaluate(environment) for marker in markers)
        except Exception:  # pragma: no cover - the shape check rules this out
            # The shape check should leave nothing packaging cannot evaluate. If it ever
            # does, the marker is outside the argument, and "not covered" is the answer
            # that keeps the old, weaker verdict.
            return False
        if not holds:
            return False
    return True


# --------------------------------------------------------------------------------------
# Provenance
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Fetched:
    """Freshness of a source: when this process retrieved it.

    Every piece of evidence this server can produce is fetched at request time, so there
    is exactly one notion of freshness. Evidence carries this type directly rather than a
    one-member union: a second, non-fetched provenance would be a second claim about when
    a fact was last confirmed, and there is no such source any more.
    """

    retrieved_at: datetime


# --------------------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VersionConstraintEvidence:
    """A source that carries a machine-readable range."""

    id: EvidenceId
    tier: Tier
    source_type: SourceType
    title: str
    url: str
    substantiates: str
    expression: str
    scheme: VersionScheme
    provenance: Fetched
    # The PEP 508 marker guarding the declaration, verbatim, when it has one. It is
    # already part of ``substantiates``; kept apart so a summary that lists several ranges
    # can say which environment each one is for without parsing that sentence.
    marker: str | None = None
    # The metadata field the range was read from, as the publisher's format names it:
    # `Requires-Dist`, `Requires-Python`, `engines.node`, `peerDependencies`. A summary
    # names it in place of the rule, which is the server's word and lumps npm's
    # dependency sections together.
    declared_in: str | None = None


@dataclass(frozen=True, slots=True)
class NarrativeEvidence:
    """A source that carries no range - a release note, for instance."""

    id: EvidenceId
    tier: Tier
    source_type: SourceType
    title: str
    url: str
    substantiates: str
    provenance: Fetched


type Evidence = VersionConstraintEvidence | NarrativeEvidence


def evidence_id(evidence: Evidence) -> EvidenceId:
    return evidence.id


def evidence_sort_key(evidence: Evidence) -> tuple[int, str, str, str]:
    """Stable order for the response catalogue: ``(tier, source_type, url, id)``.

    Determinism is a tested property (03), and it is also what makes the SDK's cache
    hints meaningful: the same facts must serialise to the same bytes.
    """
    return (
        _TIER_ORDER[evidence.tier],
        evidence.source_type,
        evidence.url,
        evidence.id,
    )


# --------------------------------------------------------------------------------------
# Claims
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InstallationGate:
    """Tier A: a constraint an installer or resolver actually enforces."""

    declared_about: TargetId
    expression: str
    scheme: VersionScheme
    bounded_above: bool
    lower_bound: BoundedVersion | None
    condition: MarkerCondition | None
    evidence_id: EvidenceId
    # An npm peer the publisher marked optional in `peerDependenciesMeta`. npm does not
    # install it, but a copy that is installed beside the package must still satisfy the
    # range, so the gate decides a pair exactly as any other peer does. The flag only keeps
    # the response from calling it something the package needs.
    optional_peer: bool = False
    # An npm `optionalDependencies` entry. npm skips it where it cannot be installed (an
    # `fsevents` off macOS), but any copy it does install satisfies the range, so it gates
    # a pair like a plain dependency. The flag only changes how the response describes it.
    optional_dependency: bool = False
    # An npm `peerDependencies` entry. A peer is resolved once for the whole tree, so the
    # project's copy is the one the package uses. Any other npm dependency is resolved for
    # the package alone, and npm nests a separate copy when the project's copy is out of
    # range. The flag only changes how the response describes the gate.
    peer: bool = False
    # Declared by a URL, path, git repository or npm dist-tag (`latest`) rather than a
    # version range. The declaration is real, so the pair is not "unrelated", but what it
    # installs is not chosen from registry releases by any range: it admits and excludes
    # none of them, which is reported as its own cause rather than as no declaration.
    not_a_range: bool = False


@dataclass(frozen=True, slots=True)
class CompatibilityStatement:
    """Tier B: a publisher's explicit statement about what it supports."""

    declared_about: TargetId
    stance: Literal["supports", "excludes"]
    expression: str
    scheme: VersionScheme
    evidence_id: EvidenceId


@dataclass(frozen=True, slots=True)
class Corroboration:
    """Tier C: an enumerated positive signal. Has no stance, so it can only corroborate."""

    declared_about: TargetId
    enumerated_versions: frozenset[str]
    evidence_id: EvidenceId


type Claim = InstallationGate | CompatibilityStatement | Corroboration


def claim_tier(claim: Claim) -> Tier:
    match claim:
        case InstallationGate():
            return "A"
        case CompatibilityStatement():
            return "B"
        case Corroboration():
            return "C"
        case _:
            assert_never(claim)


def claim_evidence_id(claim: Claim) -> EvidenceId:
    match claim:
        case InstallationGate(evidence_id=identifier):
            return identifier
        case CompatibilityStatement(evidence_id=identifier):
            return identifier
        case Corroboration(evidence_id=identifier):
            return identifier
        case _:
            assert_never(claim)


# --------------------------------------------------------------------------------------
# Release facts and lookup records
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class YankedInfo:
    """A withdrawn release. A distribution state, not a compatibility judgement."""

    reason: str | None


@dataclass(frozen=True, slots=True)
class DeprecatedInfo:
    """A release its publisher has marked deprecated (npm ``deprecated``).

    Like a yank, a distribution state rather than a compatibility judgement: npm still
    installs the release and prints ``message``. Carried so the caller hears what the
    installer would have told them, verbatim and attributed to the publisher.
    """

    message: str


@dataclass(frozen=True, slots=True)
class EolPublished:
    """Upstream has announced a day-precision end-of-life date for this release line."""

    at: datetime


@dataclass(frozen=True, slots=True)
class EolUnpublished:
    """The lifecycle source answered, and announces no end-of-life date for this line.

    Upstream publishes month-precision dates (``2031-10``) for lines that have not reached
    end of life yet. A month is not a date, and padding one to a day would manufacture the
    very fact 03's staleness rule is supposed to rest on, so it is reported as unpublished.
    """


@dataclass(frozen=True, slots=True)
class EolNotApplicable:
    """The counterpart has no support lifecycle: a registry package, not a runtime."""


@dataclass(frozen=True, slots=True)
class EolUnavailable:
    """The lifecycle source could not be read, so nothing about end of life is known.

    Distinct from :class:`EolUnpublished` on purpose. "Upstream announced no date" is a
    fact the staleness rule may safely pass over; "the server could not ask" is not, and
    letting the two share a representation is what would allow a confident verdict to be
    built on a hidden failure.
    """

    detail: str


type EolStatus = EolPublished | EolUnpublished | EolNotApplicable | EolUnavailable


def official_day(moment: datetime) -> date:
    """Narrow an official instant back to the day its publisher actually stated.

    The runtime adapter widens a published day to midnight UTC so every date it handles
    has one comparable type. This is the single inverse of that widening, shared by the
    wire field and the summary sentence: two callers narrowing the same instant by
    different rules could disagree inside one response, and the response must never claim
    a time of day that no official document announced.
    """
    return moment.astimezone(UTC).date()


@dataclass(frozen=True, slots=True)
class ReleaseFacts:
    """Temporal facts the gate-shape rules of 03 step 5 need.

    ``declared_about_released_at`` powers the open-ceiling rule, and
    ``declared_about_eol`` its mirror image on the floor. The release instants are ``None``
    for relations where the question does not arise (package-to-package, for instance),
    which is why step 5 short-circuits to ``supported`` there; the end-of-life side says
    the same thing with :class:`EolNotApplicable` rather than another ``None``.
    """

    declaring_released_at: datetime | None
    declared_about_released_at: datetime | None
    declared_about_eol: EolStatus
    declaring_yanked: YankedInfo | None
    declared_about_yanked: YankedInfo | None
    declaring_deprecated: DeprecatedInfo | None = None
    declared_about_deprecated: DeprecatedInfo | None = None
    # Whether the declaring release's document records its dependency list at all. Only
    # a recorded list can show that no dependency on the counterpart was declared.
    declaring_dependencies_recorded: bool = True


@dataclass(frozen=True, slots=True)
class SourceCheck:
    """One lookup: what the server opened, *for which target*, and what came back.

    Passed *into* the decision procedure so that ``lookup_failed`` is derived from an
    explicit value rather than from a caught exception, and so the ``sources_checked``
    the caller reads is the very value the verdict was computed from.

    ``target`` and ``role`` are part of the identity of a check rather than decoration.
    Both sides of a ``pypi x pypi`` comparison read ``pypi_json``; without the target,
    one side's success and the other's failure collapse into a single unreadable row and
    the caller cannot audit which release was actually confirmed to exist.
    """

    source: SourceId
    target: Target
    role: LookupRole
    outcome: LookupOutcome
    required: bool = True
    detail: str | None = None


def source_check_sort_key(check: SourceCheck) -> tuple[int, str, str, str, int]:
    """Total order over the fields that identify a check, so output is byte-stable.

    Keyed on the check's identity rather than its outcome: two rows differing only in
    outcome are two different lookups and must not be able to swap places between runs.
    """
    return (
        _ROLE_ORDER[check.role],
        namespace_of(check.target),
        str(name_of(check.target)),
        str(version_of(check.target)),
        SOURCE_IDS.index(check.source),
    )
