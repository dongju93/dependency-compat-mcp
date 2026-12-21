"""Closed code sets for what was observed but does not change the verdict, for what could
not be checked at all, and for what actually left the verdict open.

03 insists these be codes rather than prose: a caller has to be able to branch on them,
and they have to be computed rather than written. Keeping them apart is the point -
``notices`` are confirmed facts, ``limitations`` are unchecked scope, ``decision_causes``
are the reasons a verdict could not be reached, and mixing them into one "caveats" list
would make an honest ``unknown`` indistinguishable from hedging.

The third set is the newest and the one that carries the most weight. A ``limitation`` is
coverage the server did not have (an optional source that could not be read, a claim whose
marker was never settled); a :data:`DecisionCause` is the thing that *produced* this
particular ``unknown``. Reading the first as if it were the second is exactly the confusion this
split removes - and it is why a cause carries its own evidence ids and, where one exists,
the verbatim marker, rather than a bare code the caller has to re-interpret.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Final, Literal, assert_never

from dependency_compat_mcp.domain.claims import EvidenceId, MarkerCondition
from dependency_compat_mcp.domain.errors import InvariantViolation
from dependency_compat_mcp.domain.versions import RangePosition

__all__ = [
    "CAUSE_KINDS",
    "LIMITATION_CODES",
    "NOTICE_CODES",
    "NOTICE_DETAILS",
    "CauseKind",
    "ClaimGuard",
    "ConditionalClaim",
    "DecisionCause",
    "GuardKind",
    "Limitation",
    "LimitationCode",
    "Notice",
    "NoticeCode",
    "OtherUnprovenKind",
    "RangeReading",
    "UnprovenClaim",
    "UnprovenKind",
    "cause_evidence_ids",
    "cause_kind",
    "guard_of",
    "sorted_causes",
    "sorted_limitations",
    "sorted_notices",
]

# Coverage only. What actually left a verdict open is a `DecisionCause`, never a code
# here: `open_upper_bound`, `stale_lower_bound` and `tier_c_only` used to live in this set
# and were produced on the unknown path alone, so keeping them would have stated the same
# fact twice in two shapes that could drift.
#
# `marker_guarded_claim` and `extra_guarded_claim` stay, because they are *not* confined to
# the unknown path: a target can be named by both a guarded and an unguarded declaration,
# and then the verdict is decided by the unguarded one while the guarded one remains
# unverified scope. `Supported` carries no causes, so this is the only place that says so.
# `source_unavailable` is the same shape for an *optional* lookup: the runtime lifecycle
# source is optional, so a response can be decided without it while still saying it was
# not read.
# `dependency_metadata_unrecorded` is coverage too: the registry document was read, but it
# does not record the release's dependency list at all, so the absence of a dependency on
# the counterpart is not something the server saw.
type LimitationCode = Literal[
    "marker_guarded_claim",
    "extra_guarded_claim",
    "source_unavailable",
    "dependency_metadata_unrecorded",
]

type NoticeCode = Literal[
    "subject_yanked",
    "counterpart_yanked",
    "subject_deprecated",
    "counterpart_deprecated",
    "subject_project_status",
    "counterpart_project_status",
    "gate_contradicts_statement",
    "counterpart_declares_subject",
    "runtime_named_as_package",
    "same_package",
    "same_package_runtime_requirement_changed",
    "same_package_dependencies_changed",
    "no_wheel_for_runtime",
    "no_distribution_for_runtime",
    "wheels_built_for_cpython",
    "wheels_built_for_cpython_only",
    "platform_restricted",
    "counterpart_installed_under_alias",
    "counterpart_optional_peer_without_range",
    "counterpart_dev_dependency",
    "extra_not_provided",
    "subject_extra_not_provided",
    "counterpart_extra_not_selected",
    "counterpart_environment_excluded",
    "counterpart_bundled",
    "counterpart_prerelease_excluded",
    "counterpart_nested_copy",
    "counterpart_peer_conflict",
    "counterpart_resolution_conflict",
    "pip_skips_release",
    "pip_picks_release",
    "requires_python_excludes_environment",
    "subject_requires_python_excludes_environment",
    "counterpart_requires_python_excludes_environment",
    "no_wheel_for_environment",
    "no_distribution_for_environment",
    "subject_no_wheel_for_environment",
    "subject_no_distribution_for_environment",
    "counterpart_no_wheel_for_environment",
    "counterpart_no_distribution_for_environment",
    "counterpart_platform_restricted",
    "platform_excludes_environment",
    "subject_platform_excludes_environment",
    "counterpart_platform_excludes_environment",
    "runtime_no_build_for_environment",
    "runtime_end_of_life",
    "newest_admitted",
    "engines_node_mismatch",
    "engines_node_undeclared",
    "subject_package_not_found",
    "subject_version_not_found",
    "counterpart_package_not_found",
    "counterpart_version_not_found",
    "subject_newest_in_line",
    "counterpart_newest_in_line",
]

LIMITATION_CODES: Final[tuple[LimitationCode, ...]] = (
    "marker_guarded_claim",
    "extra_guarded_claim",
    "source_unavailable",
    "dependency_metadata_unrecorded",
)

NOTICE_CODES: Final[tuple[NoticeCode, ...]] = (
    "subject_yanked",
    "counterpart_yanked",
    "subject_deprecated",
    "counterpart_deprecated",
    "subject_project_status",
    "counterpart_project_status",
    "gate_contradicts_statement",
    "counterpart_declares_subject",
    "runtime_named_as_package",
    "same_package",
    "same_package_runtime_requirement_changed",
    "same_package_dependencies_changed",
    "no_wheel_for_runtime",
    "no_distribution_for_runtime",
    "wheels_built_for_cpython",
    "wheels_built_for_cpython_only",
    "platform_restricted",
    "counterpart_installed_under_alias",
    "counterpart_optional_peer_without_range",
    "counterpart_dev_dependency",
    "extra_not_provided",
    "subject_extra_not_provided",
    "counterpart_extra_not_selected",
    "counterpart_environment_excluded",
    "counterpart_bundled",
    "counterpart_prerelease_excluded",
    "counterpart_nested_copy",
    "counterpart_peer_conflict",
    "counterpart_resolution_conflict",
    "pip_skips_release",
    "pip_picks_release",
    "requires_python_excludes_environment",
    "subject_requires_python_excludes_environment",
    "counterpart_requires_python_excludes_environment",
    "no_wheel_for_environment",
    "no_distribution_for_environment",
    "subject_no_wheel_for_environment",
    "subject_no_distribution_for_environment",
    "counterpart_no_wheel_for_environment",
    "counterpart_no_distribution_for_environment",
    "counterpart_platform_restricted",
    "platform_excludes_environment",
    "subject_platform_excludes_environment",
    "counterpart_platform_excludes_environment",
    "runtime_no_build_for_environment",
    "runtime_end_of_life",
    "newest_admitted",
    "engines_node_mismatch",
    "engines_node_undeclared",
    "subject_package_not_found",
    "subject_version_not_found",
    "counterpart_package_not_found",
    "counterpart_version_not_found",
    "subject_newest_in_line",
    "counterpart_newest_in_line",
)


@dataclass(frozen=True, slots=True)
class Limitation:
    """Scope the server did *not* verify."""

    code: LimitationCode


@dataclass(frozen=True, slots=True)
class Notice:
    """A confirmed fact that does not move the verdict, with the sources it rests on.

    ``detail`` is set only on the codes :data:`NOTICE_DETAILS` lists, and means what that
    entry says. Where it is the publisher's own words - a PEP 592 yank reason, an npm
    deprecation message - it is passed through verbatim, because it is what an installer
    would print and usually the only place the replacement release is named.
    """

    code: NoticeCode
    evidence_ids: tuple[EvidenceId, ...] = field(default=())
    detail: str | None = None

    def __post_init__(self) -> None:
        # The published schema documents `detail` from NOTICE_DETAILS, so a code that
        # starts carrying one without an entry there would ship an undocumented field.
        if self.detail is not None and self.code not in NOTICE_DETAILS:
            raise InvariantViolation(
                f"notice {self.code!r} carries a detail that NOTICE_DETAILS does not "
                "describe"
            )


_YANK_REASON: Final = "the publisher's PEP 592 yank reason, verbatim"
_DEPRECATION: Final = "the npm deprecation message, verbatim"
_PROJECT_STATUS: Final = (
    "the PEP 792 status PyPI's index gives the whole project (archived, deprecated or "
    "quarantined), followed by the maintainers' reason verbatim when the index states "
    "one, as 'archived: superseded by redis'"
)
_LATEST: Final = (
    "the release the registry lists as latest, or for a runtime the newest final "
    "release its official index lists"
)
_NEWEST_IN_LINE: Final = (
    "the newest final release sharing the requested version's major and minor numbers, "
    "or its major number when none shares both, as '5.1.15'"
)
_LOWERCASE: Final = (
    "for an npm name with capitals, the lowercase spelling the registry does have"
)
_WHEEL_COVERAGE: Final = (
    "the CPython versions the release's wheels are built for, as '3.9, 3.10, 3.12+' "
    "(a trailing '+' covers that version and every later one)"
)
_REQUIRES_PYTHON: Final = "the release's Requires-Python, verbatim"
_EXTRAS: Final = (
    "the selected extras the release does not provide, PEP 685-normalised and "
    "comma-separated, as 'socks, tls'"
)
_PLATFORM: Final = (
    "the npm os, cpu and libc fields that restrict the release, as 'os: darwin; cpu: "
    "x64, arm64'"
)

# What `detail` holds, per code that sets it. Every other code leaves it null. The output
# schema's description of `detail` is rendered from this table.
NOTICE_DETAILS: Final[dict[NoticeCode, str]] = {
    "subject_yanked": _YANK_REASON,
    "counterpart_yanked": _YANK_REASON,
    "subject_deprecated": _DEPRECATION,
    "counterpart_deprecated": _DEPRECATION,
    "subject_project_status": _PROJECT_STATUS,
    "counterpart_project_status": _PROJECT_STATUS,
    "wheels_built_for_cpython": _WHEEL_COVERAGE,
    "wheels_built_for_cpython_only": _WHEEL_COVERAGE,
    "platform_restricted": _PLATFORM,
    "counterpart_platform_restricted": _PLATFORM,
    "platform_excludes_environment": _PLATFORM,
    "subject_platform_excludes_environment": _PLATFORM,
    "counterpart_platform_excludes_environment": _PLATFORM,
    "runtime_no_build_for_environment": (
        "the platforms nodejs.org publishes an official build of the Node.js release "
        "for, as 'linux-arm64, linux-x64, osx-x64, win-x64'"
    ),
    "counterpart_declares_subject": (
        "the environment marker of the other release's requirement, verbatim, when it "
        "declares the requirement only under one ('extra == \"test\"')"
    ),
    "runtime_end_of_life": (
        "the day the runtime's release line reached end of life, as '2025-04-30'"
    ),
    "pip_picks_release": (
        "the release an unpinned pip install takes on that Python, by the JSON simple "
        "index now: the newest final one with an unyanked file whose requires-python "
        "admits it and that installs there, as '2.1.3'"
    ),
    "newest_admitted": (
        "the newest final release of the rejected package or runtime that every range "
        "behind the unsupported answer admits, as '3.8.1'"
    ),
    "counterpart_dev_dependency": (
        "the range the declaring release gives the other one in devDependencies, verbatim"
    ),
    "extra_not_provided": _EXTRAS,
    "subject_extra_not_provided": _EXTRAS,
    "counterpart_extra_not_selected": (
        "the environment marker of the declaring release's requirement, verbatim"
    ),
    "counterpart_environment_excluded": (
        "the environment marker of the declaring release's requirement, verbatim"
    ),
    "requires_python_excludes_environment": _REQUIRES_PYTHON,
    "subject_requires_python_excludes_environment": _REQUIRES_PYTHON,
    "counterpart_requires_python_excludes_environment": _REQUIRES_PYTHON,
    "subject_package_not_found": _LOWERCASE,
    "counterpart_package_not_found": _LOWERCASE,
    "subject_version_not_found": _LATEST,
    "counterpart_version_not_found": _LATEST,
    "same_package_runtime_requirement_changed": (
        "the runtime range each release states, older release first, as "
        "'Requires-Python >=3.7 in 2.31.0, >=3.8 in 2.32.3' ('none' for a release that "
        "states none)"
    ),
    "same_package_dependencies_changed": (
        "how the dependencies every default install applies differ, older release to "
        "newer, one item per package joined by '; ', as 'added pydantic-core "
        "==2.27.2; dropped chardet; changed urllib3 <2 to <3' (each range as its "
        "release states it)"
    ),
    "subject_newest_in_line": _NEWEST_IN_LINE,
    "counterpart_newest_in_line": _NEWEST_IN_LINE,
}


def sorted_limitations(limitations: Iterable[Limitation]) -> tuple[Limitation, ...]:
    """De-duplicate and order by the declared code order, for byte-stable output."""
    unique = {limitation.code: limitation for limitation in limitations}
    return tuple(unique[code] for code in LIMITATION_CODES if code in unique)


def sorted_notices(notices: Iterable[Notice]) -> tuple[Notice, ...]:
    """Merge notices sharing a code, union their evidence, and order by the code order.

    Each code names one release, so two notices sharing it describe the same fact and
    carry the same ``detail``; the first non-empty one is kept.
    """
    merged: dict[NoticeCode, set[EvidenceId]] = {}
    details: dict[NoticeCode, str] = {}
    for notice in notices:
        merged.setdefault(notice.code, set()).update(notice.evidence_ids)
        if notice.detail and notice.code not in details:
            details[notice.code] = notice.detail
    return tuple(
        Notice(
            code=code,
            evidence_ids=tuple(sorted(merged[code])),
            detail=details.get(code),
        )
        for code in NOTICE_CODES
        if code in merged
    )


# --------------------------------------------------------------------------------------
# Decision causes
# --------------------------------------------------------------------------------------

type GuardKind = Literal["environment_marker", "extra_marker"]

# Every cause kind except the conditional one, which is a separate type because it
# carries a marker. Named so the summary table can be keyed by it and be *total*: adding
# a kind without a sentence for it then fails to type-check rather than at request time.
type OtherUnprovenKind = Literal[
    "release_order_unavailable",
    "stale_lower_bound",
    "lifecycle_unavailable",
    "tier_c_only",
    "claim_outside_range",
    "uncomparable_claim",
    "declared_without_range",
]

type UnprovenKind = Literal["open_upper_bound"] | OtherUnprovenKind

type RangeReading = Literal["admits", "admits_without_upper_bound", "excludes"]

type CauseKind = Literal["conditional_claim"] | UnprovenKind

# Priority order, most actionable to the caller first, and the tie-break that makes the
# rendered summary deterministic. A conditional claim leads because the caller can settle
# it by naming an environment or an extra; the two bound rules follow because they describe
# evidence that exists but stops short. Each is paired with the case where the *same*
# open-ended gate was read but the fact that would close it could not be: publication order
# for the ceiling, the support schedule for the floor. Those pairs are adjacent because the
# difference between them is what the caller can do next, and neither may be silently
# outranked into a decided verdict. The last three report claims that were read and decided
# nothing.
CAUSE_KINDS: Final[tuple[CauseKind, ...]] = (
    "conditional_claim",
    "open_upper_bound",
    "release_order_unavailable",
    "stale_lower_bound",
    "lifecycle_unavailable",
    "tier_c_only",
    "claim_outside_range",
    "uncomparable_claim",
    "declared_without_range",
)

_CAUSE_ORDER: Final[dict[CauseKind, int]] = {
    kind: index for index, kind in enumerate(CAUSE_KINDS)
}

_GUARD_ORDER: Final[dict[GuardKind, int]] = {"environment_marker": 0, "extra_marker": 1}


@dataclass(frozen=True, slots=True)
class ClaimGuard:
    """The undecided condition on a claim, carried verbatim.

    Only the two *undecidable* markers can appear. A marker that names no environment
    variable is settled during classification and never reaches a cause, so "a conditional
    claim whose condition is already decided" has no representation here.
    """

    kind: GuardKind
    expression: str
    variables: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConditionalClaim:
    """A claim that neither applies nor drops out until an environment is supplied.

    ``range_reading`` is how the claim's own range reads the counterpart release in an
    environment where the condition holds, by the installer's rules: ``admits``, admits
    but has no upper bound, or ``excludes``. It is not a verdict for that environment -
    an open range still needs the release-order reading an unconditional one gets - and it
    is ``None`` when the range cannot be compared, or when several claims under the same
    marker read differently. ``range_expression`` is that range, for the summary only.
    """

    condition: ClaimGuard
    evidence_ids: tuple[EvidenceId, ...]
    kind: Literal["conditional_claim"] = "conditional_claim"
    range_reading: RangeReading | None = None
    range_expression: str | None = None

    def __post_init__(self) -> None:
        _require_evidence(self.kind, self.evidence_ids)


@dataclass(frozen=True, slots=True)
class UnprovenClaim:
    """Evidence was found and read, but it stops short of settling the question."""

    kind: UnprovenKind
    evidence_ids: tuple[EvidenceId, ...]
    # Only for `claim_outside_range`: whether the release is older than every branch of
    # the stated range, newer than every branch, or neither. It narrows what the caller
    # reads, never the verdict, because a range still says nothing about what it leaves
    # out (03).
    position: RangePosition | None = None

    def __post_init__(self) -> None:
        _require_evidence(self.kind, self.evidence_ids)
        if self.position is not None and self.kind != "claim_outside_range":
            raise InvariantViolation(
                f"only claim_outside_range carries a position, not {self.kind!r}"
            )


def _require_evidence(kind: CauseKind, evidence_ids: tuple[EvidenceId, ...]) -> None:
    """A cause with no source behind it is the same defect as an unevidenced verdict.

    ``Supported`` and ``Unsupported`` already refuse it, and a cause is held to the same
    rule: the whole point of the field is to hand the caller something to go read, so
    "the evidence was insufficient, and here is nothing to look at" must not be
    constructible. Enforcing it only in the response model would have made it a
    serialisation failure instead of an impossible value.
    """
    if not evidence_ids:
        raise InvariantViolation(f"decision cause {kind!r} must cite an evidence id")


type DecisionCause = ConditionalClaim | UnprovenClaim


def cause_kind(cause: DecisionCause) -> CauseKind:
    match cause:
        case ConditionalClaim():
            return "conditional_claim"
        case UnprovenClaim(kind=kind):
            return kind
        case _:
            assert_never(cause)


def cause_evidence_ids(cause: DecisionCause) -> tuple[EvidenceId, ...]:
    match cause:
        case ConditionalClaim(evidence_ids=ids) | UnprovenClaim(evidence_ids=ids):
            return ids
        case _:
            assert_never(cause)


def guard_of(condition: MarkerCondition) -> ClaimGuard | None:
    """Project a marker onto a guard, or ``None`` when the marker is already decided."""
    match condition.decidability:
        case "environment_dependent":
            kind: GuardKind = "environment_marker"
        case "extra_guarded":
            kind = "extra_marker"
        case "always_true" | "always_false":
            return None
        case never:
            assert_never(never)
    return ClaimGuard(
        kind=kind, expression=condition.expression, variables=condition.variables
    )


def _cause_identity(cause: DecisionCause) -> tuple[CauseKind, str]:
    match cause:
        case ConditionalClaim(condition=condition):
            # Two different markers are two different reasons, so the expression is part
            # of the identity. Merging them would hide one of them from the caller.
            return ("conditional_claim", condition.expression)
        case UnprovenClaim(kind=kind, position=position):
            # Two statements missing the release on different sides are two different
            # facts, so the position is part of the identity rather than merged away.
            return (kind, position or "")
        case _:
            assert_never(cause)


def _with_evidence(
    cause: DecisionCause, evidence_ids: tuple[EvidenceId, ...]
) -> DecisionCause:
    match cause:
        case ConditionalClaim():
            return replace(cause, evidence_ids=evidence_ids)
        case UnprovenClaim(kind=kind, position=position):
            return UnprovenClaim(
                kind=kind, evidence_ids=evidence_ids, position=position
            )
        case _:
            assert_never(cause)


def sorted_causes(causes: Iterable[DecisionCause]) -> tuple[DecisionCause, ...]:
    """Merge causes sharing an identity, union their evidence, and order by priority.

    The order is the one :mod:`dependency_compat_mcp.domain.summaries` reads to pick the
    sentence, so it is fixed here rather than at the rendering site: the same facts must
    produce the same first cause and therefore the same summary.
    """
    merged: dict[tuple[CauseKind, str], DecisionCause] = {}
    evidence: dict[tuple[CauseKind, str], list[EvidenceId]] = {}
    for cause in causes:
        identity = _cause_identity(cause)
        kept = merged.setdefault(identity, cause)
        if (
            isinstance(kept, ConditionalClaim)
            and isinstance(cause, ConditionalClaim)
            and (kept.range_reading, kept.range_expression)
            != (cause.range_reading, cause.range_expression)
        ):
            # Two ranges under one marker apply together; neither reading alone describes
            # the pair, so neither is reported.
            merged[identity] = replace(kept, range_reading=None, range_expression=None)
        seen = evidence.setdefault(identity, [])
        for identifier in cause_evidence_ids(cause):
            if identifier not in seen:
                seen.append(identifier)

    def order(identity: tuple[CauseKind, str]) -> tuple[int, int, str]:
        # Among conditional claims, an environment marker comes before an extra. It can
        # apply to a plain install, while an extra applies only when the caller opts into
        # it, so leading with whichever extra sorts first alphabetically (sqlalchemy's
        # `extra == "aiomysql"` ahead of its platform marker for greenlet) would open the
        # summary on the least likely reading.
        cause = merged[identity]
        guard_rank = (
            _GUARD_ORDER[cause.condition.kind]
            if isinstance(cause, ConditionalClaim)
            else 0
        )
        return (_CAUSE_ORDER[identity[0]], guard_rank, identity[1])

    return tuple(
        _with_evidence(merged[identity], tuple(evidence[identity]))
        for identity in sorted(merged, key=order)
    )
