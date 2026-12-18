"""The decision procedure (03 [5]): a pure, total function over a valid input.

The whole of steps 0-7 lives here and nothing else does. The function knows nothing about
networks, clocks, randomness or models; an adapter has already turned raw JSON into
:class:`~dependency_compat_mcp.domain.claims.Claim` values and
:class:`~dependency_compat_mcp.domain.claims.SourceCheck` records, so the same input always
produces the same verdict. That is what makes the SDK cache hints of 01 meaningful and what
makes the determinism test of 03 able to fail if a model is ever inserted into this path.

Three structural decisions carry most of the correctness:

* The result is a sum type. ``Supported``/``Unsupported`` *cannot be constructed* without
  at least one supporting evidence id, and ``Unknown`` has no evidence-id field at all, so
  04's "a verdict is never unevidenced" invariant has no representable counterexample.
* Claim classification is a separate, closed step. Every claim lands in exactly one bucket
  (or is dropped because its own marker rules it out), and the verdict steps only read
  buckets - so "which evidence supported the verdict" is never re-derived later.
* An ``unknown`` that says "the evidence was insufficient" has to say *what* was
  insufficient. ``Unknown`` refuses to be constructed with that reason and an empty
  ``causes``, and refuses to carry causes under any other reason, so "insufficient, but
  the server will not say why" has no representation either.
* Anything outside the documented combinations raises
  :class:`~dependency_compat_mcp.domain.errors.InvariantViolation` rather than degrading to
  ``unknown``. An internal defect must not be able to hide inside a normal result.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Literal, assert_never

from dependency_compat_mcp.domain.claims import (
    Claim,
    CompatibilityStatement,
    Corroboration,
    DeprecatedInfo,
    EolNotApplicable,
    EolPublished,
    EolUnavailable,
    EolUnpublished,
    EvidenceId,
    InstallationGate,
    MarkerCondition,
    ReleaseFacts,
    SourceCheck,
    YankedInfo,
    covers_every_python_version,
)
from dependency_compat_mcp.domain.diagnostics import (
    ClaimGuard,
    ConditionalClaim,
    DecisionCause,
    Limitation,
    LimitationCode,
    Notice,
    RangeReading,
    UnprovenClaim,
    UnprovenKind,
    guard_of,
    sorted_causes,
    sorted_limitations,
    sorted_notices,
)
from dependency_compat_mcp.domain.errors import InvariantViolation
from dependency_compat_mcp.domain.relations import ResolvedRelation
from dependency_compat_mcp.domain.targets import ExactVersion, TargetId, version_of
from dependency_compat_mcp.domain.versions import (
    admits,
    admitted_under_ceiling,
    position_outside,
    release_tuple,
)

__all__ = [
    "EvaluationInput",
    "Supported",
    "Unknown",
    "UnknownReason",
    "Unsupported",
    "Verdict",
    "coverage_limitations",
    "evaluate",
    "release_state_notices",
]

type UnknownReason = Literal[
    "release_not_found",
    "lookup_failed",
    "relation_not_supported",
    "conflicting_evidence",
    "insufficient_evidence",
    "evidence_not_found",
    "no_declared_relationship",
]

type _Bucket = Literal[
    "gate_violated",
    "gate_satisfied",
    "stated_excludes",
    "stated_includes",
    "corroborates",
    "indeterminate",
]


# --------------------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EvaluationInput:
    """Everything the decision procedure is allowed to see, already normalised.

    The constructor refuses the one combination the rest of this module would otherwise
    have to defend against on every read: a claim that talks about some *other* target than
    the relation's ``declared_about``. Such an input is an adapter defect, not thin
    evidence, so it must be impossible to hand to :func:`evaluate`.
    """

    relation: ResolvedRelation
    claims: tuple[Claim, ...]
    facts: ReleaseFacts
    lookups: tuple[SourceCheck, ...]
    declaring_release_found: bool
    declared_about_release_found: bool

    def __post_init__(self) -> None:
        expected = TargetId.of(self.relation.declared_about)
        for claim in self.claims:
            if claim.declared_about != expected:
                raise InvariantViolation(
                    f"claim {_claim_evidence_id(claim)!r} is about "
                    f"{claim.declared_about!r}, but the relation is declared about "
                    f"{expected!r}; the adapter normalised the claim for a different "
                    "relation."
                )


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Supported:
    """Explicit evidence admits the pair. Never constructible without that evidence."""

    verdict_evidence_ids: tuple[EvidenceId, ...]
    notices: tuple[Notice, ...]
    limitations: tuple[Limitation, ...]

    def __post_init__(self) -> None:
        if not self.verdict_evidence_ids:
            raise InvariantViolation(
                "a supported verdict must cite at least one evidence id"
            )


@dataclass(frozen=True, slots=True)
class Unsupported:
    """Explicit evidence rejects the pair. Never constructible without that evidence."""

    verdict_evidence_ids: tuple[EvidenceId, ...]
    notices: tuple[Notice, ...]
    limitations: tuple[Limitation, ...]

    def __post_init__(self) -> None:
        if not self.verdict_evidence_ids:
            raise InvariantViolation(
                "an unsupported verdict must cite at least one evidence id"
            )


@dataclass(frozen=True, slots=True)
class Unknown:
    """Neither side is provable from what was found. A normal result, not a failure.

    It has no ``verdict_evidence_ids`` field: an ``unknown`` that cited supporting evidence
    would be a contradiction, so the type does not offer the field to fill in.

    ``causes`` is the mirror image. Every other reason names its own cause - a lookup
    failed, a release is missing, two statements disagree - and needs nothing further.
    ``insufficient_evidence`` is the only reason that is a category rather than a fact, so
    it is the only one that must be accompanied by causes, and the only one allowed to
    carry them.

    The causes are ordered *here* rather than by whichever factory built the value.
    ``summaries`` narrates ``causes[0]``, so "the sentence names the leading structured
    cause" is a property of the type; leaving the ordering to a helper would have made it
    a property of remembering to call one.
    """

    reason: UnknownReason
    notices: tuple[Notice, ...]
    limitations: tuple[Limitation, ...]
    causes: tuple[DecisionCause, ...] = ()

    def __post_init__(self) -> None:
        if bool(self.causes) != (self.reason == "insufficient_evidence"):
            raise InvariantViolation(
                "decision causes belong to insufficient_evidence and to no other "
                f"reason; got reason={self.reason!r} with {len(self.causes)} cause(s)"
            )
        object.__setattr__(self, "causes", sorted_causes(self.causes))


type Verdict = Supported | Unsupported | Unknown


# --------------------------------------------------------------------------------------
# Step 1: claim classification
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Applies:
    """The claim says something about the exact version under evaluation."""

    bucket: _Bucket
    evidence_id: EvidenceId
    limitation: LimitationCode | None = None
    closes_ceiling: bool = False
    cause: DecisionCause | None = None
    # Set only on a conditional gate whose own range rejects the version: wherever its
    # condition holds, the pair does not install. Such a gate cannot decide the verdict,
    # but it does forbid `supported`, which would otherwise be a claim about every
    # environment that this declaration contradicts in some of them.
    blocks_support: bool = False
    # Set only on a support statement whose range has no ceiling. Such a statement admits
    # the version for the same reason an open gate does - nobody wrote an end to it - so it
    # is subject to the same ceiling and floor rules before it may stand as support.
    open_ended: bool = False
    # Set only on a conditional gate whose open range admits the version. Wherever its
    # condition holds, it adds to the unconditional gates on the same release a range that
    # neither rejects this version nor closes a ceiling, so beside a decided unconditional
    # gate it cannot change any outcome and is not a reason for one. `numpy>=1.25; extra ==
    # "dev"` next to `numpy>=1.23` is the common case.
    inert: bool = False


@dataclass(frozen=True, slots=True)
class _DoesNotApply:
    """The claim's own condition removes it from the question entirely.

    Distinct from ``indeterminate``: a marker that is false in every environment does not
    leave the answer open, it means the dependency is simply not part of this install. No
    limitation is recorded, because nothing went unchecked.
    """


type _Outcome = _Applies | _DoesNotApply


@dataclass(frozen=True, slots=True)
class _Buckets:
    """Step 1's output: claim evidence ids grouped by what they establish."""

    gate_violated: tuple[EvidenceId, ...]
    gate_satisfied: tuple[EvidenceId, ...]
    stated_excludes: tuple[EvidenceId, ...]
    stated_includes: tuple[EvidenceId, ...]
    corroborates: tuple[EvidenceId, ...]
    indeterminate: tuple[EvidenceId, ...]
    closed_ceiling: bool
    limitations: tuple[LimitationCode, ...]
    # One per claim that landed in `indeterminate`, carrying why it decided nothing. The
    # bucket holds evidence ids only, so without this the reason would have to be
    # re-derived downstream from prose.
    causes: tuple[DecisionCause, ...]
    # The subset of `causes` that belongs to a conditional gate rejecting the version.
    # Kept apart because these, unlike the rest, are reasons a `supported` reached through
    # some other claim would overstate the evidence.
    support_blockers: tuple[DecisionCause, ...]
    # The subset of `stated_includes` whose range is open above. Every inclusion still
    # counts for steps 2 and 3, but only a bounded one is a statement about this exact
    # version on its own; an open one has to pass the ceiling and floor rules first.
    open_includes: tuple[EvidenceId, ...]


def _claim_evidence_id(claim: Claim) -> EvidenceId:
    match claim:
        case InstallationGate(evidence_id=identifier):
            return identifier
        case CompatibilityStatement(evidence_id=identifier):
            return identifier
        case Corroboration(evidence_id=identifier):
            return identifier
        case _:
            assert_never(claim)


def _conditional_cause(
    condition: MarkerCondition,
    evidence_id: EvidenceId,
    *,
    range_reading: RangeReading | None,
    range_expression: str,
) -> DecisionCause:
    """Wrap an undecidable marker as the cause it is.

    Called only from the two branches whose ``decidability`` is undecidable, so
    :func:`guard_of` cannot answer ``None`` here; if it ever does, the classifier and the
    guard projection have drifted apart and that is a defect, not thin evidence.
    """
    guard: ClaimGuard | None = guard_of(condition)
    if guard is None:  # pragma: no cover - unreachable by construction
        raise InvariantViolation(
            f"a decided marker reached the conditional branch: {condition.expression!r}"
        )
    return ConditionalClaim(
        condition=guard,
        evidence_ids=(evidence_id,),
        range_reading=range_reading,
        range_expression=range_expression if range_reading is not None else None,
    )


def _classify_gate(gate: InstallationGate, version: ExactVersion) -> _Outcome:
    condition = gate.condition
    admitted = admits(gate.expression, gate.scheme, version)
    if condition is not None:
        # A conditional gate whose range rejects the version is violated in every
        # environment where its condition holds. It still decides nothing - the server
        # is never given that environment - but it rules out `supported`, because a
        # supported verdict built from an unconditional sibling would assert the pair
        # installs everywhere. A range that admits the version (or cannot be compared)
        # threatens no environment and stays plain unverified scope.
        blocks_support = admitted is False
        inert = (
            admitted is True
            and not gate.bounded_above
            and admitted_under_ceiling(gate.expression, gate.scheme, version)
            is not True
        )
        reading: RangeReading | None
        if admitted is None or gate.not_a_range:
            reading = None
        elif not admitted:
            reading = "excludes"
        else:
            reading = "admits_without_upper_bound" if inert else "admits"
        match condition.decidability:
            case "always_false":
                return _DoesNotApply()
            case "environment_dependent":
                # The server is never given the environment that would settle the marker
                # (02), and guessing a truth value would be invisible to the caller.
                return _Applies(
                    bucket="indeterminate",
                    evidence_id=gate.evidence_id,
                    limitation="marker_guarded_claim",
                    cause=_conditional_cause(
                        condition,
                        gate.evidence_id,
                        range_reading=reading,
                        range_expression=gate.expression,
                    ),
                    blocks_support=blocks_support,
                    inert=inert,
                )
            case "extra_guarded":
                return _Applies(
                    bucket="indeterminate",
                    evidence_id=gate.evidence_id,
                    limitation="extra_guarded_claim",
                    cause=_conditional_cause(
                        condition,
                        gate.evidence_id,
                        range_reading=reading,
                        range_expression=gate.expression,
                    ),
                    blocks_support=blocks_support,
                    inert=inert,
                )
            case "always_true":
                pass
            case never:
                assert_never(never)

    if admitted is None:
        # Different schemes, or an expression this ecosystem's parser rejects. Comparing
        # across schemes is forbidden by 03, so the claim decides nothing here. A URL or
        # tag in place of a range is the common case, and is named apart so the caller
        # learns that the package is declared, just not by any range.
        return _Applies(
            bucket="indeterminate",
            evidence_id=gate.evidence_id,
            cause=UnprovenClaim(
                kind=(
                    "declared_without_range"
                    if gate.not_a_range
                    else "uncomparable_claim"
                ),
                evidence_ids=(gate.evidence_id,),
            ),
        )
    if admitted:
        return _Applies(
            bucket="gate_satisfied",
            evidence_id=gate.evidence_id,
            # Either the whole range is closed, or a closed branch of an npm union admits
            # this version - the same reading the statement classifier uses below.
            closes_ceiling=gate.bounded_above
            or admitted_under_ceiling(gate.expression, gate.scheme, version) is True,
        )
    return _Applies(bucket="gate_violated", evidence_id=gate.evidence_id)


def _classify_statement(
    statement: CompatibilityStatement, version: ExactVersion
) -> _Outcome:
    admitted = admits(statement.expression, statement.scheme, version)
    if admitted is None:
        return _Applies(
            bucket="indeterminate",
            evidence_id=statement.evidence_id,
            cause=UnprovenClaim(
                kind="uncomparable_claim", evidence_ids=(statement.evidence_id,)
            ),
        )
    if not admitted:
        # A range that does not cover the version says nothing *about* that version.
        # Reading "supports >=3.10,<3.14" as an exclusion of 3.14 would be absence-as-
        # evidence, which 03 forbids outright. The two ways a statement can decide
        # nothing are reported apart, because only this one means the author did write a
        # range and simply did not write it about this release.
        return _Applies(
            bucket="indeterminate",
            evidence_id=statement.evidence_id,
            cause=UnprovenClaim(
                kind="claim_outside_range",
                evidence_ids=(statement.evidence_id,),
                position=position_outside(
                    statement.expression, statement.scheme, version
                ),
            ),
        )
    match statement.stance:
        case "supports":
            # Read the same way as an open gate (03, step 5): `engines.node: ">=0.10.0"`
            # written in 2019 is not a statement that Node 22 is supported. The question is
            # whether a *closed* part of the range admits this version, so the `^18.0.0`
            # of `^18.0.0 || >=20.0.0` still states 18.x. An unparseable range cannot be
            # shown to close, so it counts as open.
            return _Applies(
                bucket="stated_includes",
                evidence_id=statement.evidence_id,
                open_ended=admitted_under_ceiling(
                    statement.expression, statement.scheme, version
                )
                is not True,
            )
        case "excludes":
            return _Applies(bucket="stated_excludes", evidence_id=statement.evidence_id)
        case never:
            assert_never(never)


def _dotted_release(entry: str) -> tuple[int, ...] | None:
    """Parse an enumerated version label into its numeric release, or ``None``.

    Tier C labels (PyPI classifiers and the like) are plain strings with no scheme
    attached, so they are read numerically rather than through either ecosystem's parser.
    """
    parts = entry.split(".")
    try:
        return tuple(int(part) for part in parts)
    except ValueError:
        return None


def _classify_corroboration(
    corroboration: Corroboration, version: ExactVersion
) -> _Outcome:
    raw = str(version)
    enumerated = raw in corroboration.enumerated_versions
    if not enumerated:
        release = release_tuple(version)
        for entry in corroboration.enumerated_versions:
            parsed = _dotted_release(entry)
            # `3.13` enumerates `3.13.1`; `3.1` does not, because the comparison is on
            # release components rather than on the printed string.
            if parsed is not None and release[: len(parsed)] == parsed:
                enumerated = True
                break
    if not enumerated:
        # Absence from an enumeration is never evidence against (03, absolute rule 2).
        return _DoesNotApply()
    return _Applies(bucket="corroborates", evidence_id=corroboration.evidence_id)


def _classify(claim: Claim, version: ExactVersion) -> _Outcome:
    match claim:
        case InstallationGate():
            return _classify_gate(claim, version)
        case CompatibilityStatement():
            return _classify_statement(claim, version)
        case Corroboration():
            return _classify_corroboration(claim, version)
        case _:
            assert_never(claim)


def _partitioned_gates(
    claims: Sequence[Claim], version: ExactVersion
) -> _Applies | None:
    """How the marker-guarded gates classify when, together, they are unconditional.

    A release may split one requirement across Python versions instead of writing it once:
    ``numpy>=1.22.4; python_version < "3.11"``, ``numpy>=1.23.2; python_version ==
    "3.11"``, ``numpy>=1.26.0; python_version >= "3.12"``. Each line alone is conditional,
    but when their markers between them hold for every ``python_version`` there is no
    environment in which the dependency is missing, so the server needs no environment to
    read them:

    * if every one of them admits the version, the declaration is met wherever it
      applies - the fact an unconditional satisfied gate states;
    * if every one of them rejects it, the declaration is violated wherever it applies,
      and some line applies everywhere - the fact an unconditional violated gate states.

    Returns the shared classification (its ``evidence_id`` is filled in per gate by the
    caller), or ``None`` when the gates do not qualify and each is classified on its own.
    A group whose lines disagree, or that holds a range which cannot be compared, does
    depend on the environment, and the per-gate rules already say so.
    """
    gates = [
        claim
        for claim in claims
        if isinstance(claim, InstallationGate)
        and claim.condition is not None
        and claim.condition.decidability == "environment_dependent"
    ]
    if not gates:
        return None
    admitted = {admits(g.expression, g.scheme, version) for g in gates}
    if admitted not in ({True}, {False}):
        return None
    conditions = [g.condition for g in gates if g.condition is not None]
    if not covers_every_python_version(conditions):
        return None
    if admitted == {False}:
        return _Applies(bucket="gate_violated", evidence_id=gates[0].evidence_id)
    # The group is only as closed as its most open member: in a Python version where
    # just an open-ended line applies, nobody wrote an end to the range.
    return _Applies(
        bucket="gate_satisfied",
        evidence_id=gates[0].evidence_id,
        closes_ceiling=all(
            g.bounded_above
            or admitted_under_ceiling(g.expression, g.scheme, version) is True
            for g in gates
        ),
    )


def _classify_all(claims: Sequence[Claim], version: ExactVersion) -> _Buckets:
    grouped: dict[_Bucket, list[EvidenceId]] = {
        "gate_violated": [],
        "gate_satisfied": [],
        "stated_excludes": [],
        "stated_includes": [],
        "corroborates": [],
        "indeterminate": [],
    }
    limitations: list[LimitationCode] = []
    causes: list[DecisionCause] = []
    support_blockers: list[DecisionCause] = []
    open_includes: list[EvidenceId] = []
    closed_ceiling = False

    partitioned = _partitioned_gates(claims, version)
    outcomes: list[_Outcome] = []
    for claim in claims:
        if (
            partitioned is not None
            and isinstance(claim, InstallationGate)
            and claim.condition is not None
            and claim.condition.decidability == "environment_dependent"
        ):
            outcomes.append(replace(partitioned, evidence_id=claim.evidence_id))
        else:
            outcomes.append(_classify(claim, version))
    # Only an unconditional gate, or a partition that covers every environment, lands in
    # these two buckets, and either one already decides what an inert gate would add to.
    decided_unconditionally = any(
        isinstance(outcome, _Applies)
        and outcome.bucket in ("gate_satisfied", "gate_violated")
        for outcome in outcomes
    )
    for outcome in outcomes:
        match outcome:
            case _DoesNotApply():
                continue
            case _Applies(bucket=bucket, evidence_id=identifier):
                if identifier not in grouped[bucket]:
                    grouped[bucket].append(identifier)
                if outcome.limitation is not None:
                    limitations.append(outcome.limitation)
                if outcome.cause is not None and not (
                    outcome.inert and decided_unconditionally
                ):
                    causes.append(outcome.cause)
                    if outcome.blocks_support:
                        support_blockers.append(outcome.cause)
                if outcome.open_ended and identifier not in open_includes:
                    open_includes.append(identifier)
                # One closed ceiling bounds the conjunction of gates, so `any` is the
                # right reading of "the author enumerated the supported range".
                closed_ceiling = closed_ceiling or outcome.closes_ceiling
            case _:
                assert_never(outcome)

    return _Buckets(
        gate_violated=tuple(grouped["gate_violated"]),
        gate_satisfied=tuple(grouped["gate_satisfied"]),
        stated_excludes=tuple(grouped["stated_excludes"]),
        stated_includes=tuple(grouped["stated_includes"]),
        corroborates=tuple(grouped["corroborates"]),
        indeterminate=tuple(grouped["indeterminate"]),
        closed_ceiling=closed_ceiling,
        limitations=tuple(limitations),
        causes=tuple(causes),
        support_blockers=tuple(support_blockers),
        open_includes=tuple(open_includes),
    )


# --------------------------------------------------------------------------------------
# Diagnostics shared with `get_compatibility_context`
# --------------------------------------------------------------------------------------


def coverage_limitations(lookups: Iterable[SourceCheck]) -> tuple[Limitation, ...]:
    """Limitations derivable from coverage alone, independent of any verdict.

    Both tools compute these the same way on purpose (03): what the server failed to open
    is a fact about the request, not about the answer, so it must not change shape between
    ``check_compatibility`` and ``get_compatibility_context``.
    """
    limitations: list[Limitation] = []
    for check in lookups:
        # A required source that failed is reported as `lookup_failed`, not as a
        # limitation; these two cases are the ones that leave optional scope unchecked.
        if (not check.required and check.outcome == "failed") or (
            check.required and check.outcome == "skipped"
        ):
            limitations.append(Limitation("source_unavailable"))
            break

    return tuple(limitations)


def _release_state_notices(
    relation: ResolvedRelation, facts: ReleaseFacts
) -> list[Notice]:
    """Map yanked and deprecated releases onto the *caller's* subject/counterpart vocabulary.

    The notice codes are relative to the argument order the caller used, while the facts
    are relative to the declaring side. Under ``direction = "reversed"`` those differ, so
    the mapping is computed rather than assumed.
    """
    declaring_is_subject = relation.declaring == relation.subject
    declaring_side = "subject" if declaring_is_subject else "counterpart"
    declared_side = "counterpart" if declaring_is_subject else "subject"
    return [
        *release_state_notices(
            declaring_side, facts.declaring_yanked, facts.declaring_deprecated
        ),
        *release_state_notices(
            declared_side, facts.declared_about_yanked, facts.declared_about_deprecated
        ),
    ]


def release_state_notices(
    side: Literal["subject", "counterpart"],
    yanked: YankedInfo | None,
    deprecated: DeprecatedInfo | None,
) -> list[Notice]:
    """The notices one release's distribution state produces, named for ``side``.

    Shared with ``get_compatibility_context`` so a yank or deprecation reads the same on
    both tools.
    """
    notices: list[Notice] = []
    if yanked is not None:
        notices.append(
            Notice(
                "subject_yanked" if side == "subject" else "counterpart_yanked",
                detail=yanked.reason,
            )
        )
    if deprecated is not None:
        notices.append(
            Notice(
                "subject_deprecated" if side == "subject" else "counterpart_deprecated",
                detail=deprecated.message,
            )
        )
    return notices


# --------------------------------------------------------------------------------------
# Result constructors
# --------------------------------------------------------------------------------------


def _dedup(identifiers: Iterable[EvidenceId]) -> tuple[EvidenceId, ...]:
    seen: dict[EvidenceId, None] = {}
    for identifier in identifiers:
        seen.setdefault(identifier, None)
    return tuple(seen)


def _supported(
    evidence_ids: Iterable[EvidenceId],
    notices: Iterable[Notice],
    limitations: Iterable[Limitation],
) -> Supported:
    return Supported(
        verdict_evidence_ids=_dedup(evidence_ids),
        notices=sorted_notices(notices),
        limitations=sorted_limitations(limitations),
    )


def _unsupported(
    evidence_ids: Iterable[EvidenceId],
    notices: Iterable[Notice],
    limitations: Iterable[Limitation],
) -> Unsupported:
    return Unsupported(
        verdict_evidence_ids=_dedup(evidence_ids),
        notices=sorted_notices(notices),
        limitations=sorted_limitations(limitations),
    )


def _unknown(
    reason: UnknownReason,
    notices: Iterable[Notice],
    limitations: Iterable[Limitation],
    causes: Iterable[DecisionCause] = (),
) -> Unknown:
    return Unknown(
        reason=reason,
        notices=sorted_notices(notices),
        limitations=sorted_limitations(limitations),
        # Not sorted here: `Unknown` owns that, so every path gets the same order.
        causes=tuple(causes),
    )


# --------------------------------------------------------------------------------------
# Steps 5 and 6
# --------------------------------------------------------------------------------------


type _ReleaseOrder = Literal["not_newer", "newer", "unavailable"]


def _declared_about_release_order(facts: ReleaseFacts) -> _ReleaseOrder:
    """Order the two publication instants without folding missing data into a fact.

    A missing instant is ``unavailable``, not ``not_newer``. An open-ended gate written at
    an unknown time cannot prove that a counterpart was already in scope, so treating the
    absent timestamp as a false comparison would let incomplete source metadata become a
    confident ``supported`` verdict.
    """
    if facts.declaring_released_at is None or facts.declared_about_released_at is None:
        return "unavailable"
    if facts.declared_about_released_at > facts.declaring_released_at:
        return "newer"
    return "not_newer"


type _FloorCheck = Literal["not_stale", "stale", "uncheckable"]


def _lower_bound_check(facts: ReleaseFacts) -> _FloorCheck:
    """Was the counterpart already end-of-life when the declaring release shipped?

    Three answers, not two. ``uncheckable`` is the one that matters: it means the official
    lifecycle source could not be read, so the floor rule neither fired nor was cleared.
    Folding it into ``not_stale`` would let a source failure be reported as ``supported``,
    which is the one direction this server must never fail in.

    Relations with no support lifecycle (``pypi`` x ``pypi``) answer ``not_stale``: the
    question does not arise, so step 5 short-circuits to ``supported`` there.
    """
    if facts.declaring_released_at is None:
        # Without the declaring release's own date there is nothing to compare an
        # end-of-life instant against, so the rule cannot fire whatever the lifecycle
        # source said. A failure that could not have changed this verdict is not the thing
        # that left it open, and must not be reported as a cause - it is still reported as
        # a `source_unavailable` limitation.
        return "not_stale"
    match facts.declared_about_eol:
        case EolUnavailable():
            return "uncheckable"
        case EolNotApplicable() | EolUnpublished():
            return "not_stale"
        case EolPublished(at=at):
            return "stale" if at <= facts.declaring_released_at else "not_stale"
        case never:
            assert_never(never)


def _bounded_includes(buckets: _Buckets) -> tuple[EvidenceId, ...]:
    return tuple(
        identifier
        for identifier in buckets.stated_includes
        if identifier not in buckets.open_includes
    )


def _step_five(
    buckets: _Buckets,
    facts: ReleaseFacts,
    notices: Sequence[Notice],
    limitations: Sequence[Limitation],
) -> Verdict:
    gates = buckets.gate_satisfied

    if buckets.closed_ceiling:
        # An enumerated range *is* the statement: the author named where support stops.
        return _supported(gates, notices, limitations)

    # An open support statement is no better evidence than the open gate it would back.
    corroborating = _dedup(_bounded_includes(buckets) + buckets.corroborates)
    return _settle_open_range(
        gates, corroborating, buckets, facts, notices, limitations
    )


def _settle_open_range(
    admitting: tuple[EvidenceId, ...],
    corroborating: tuple[EvidenceId, ...],
    buckets: _Buckets,
    facts: ReleaseFacts,
    notices: Sequence[Notice],
    limitations: Sequence[Limitation],
) -> Verdict:
    """Apply the ceiling and floor rules to ranges that admit the version but never end.

    ``admitting`` is the open-ended evidence - satisfied gates in step 5, support
    statements in step 6 - and is what every cause names, because it is what a caller has
    to read to see why an admitted version is still not a stated one.
    """
    gates = admitting
    match _declared_about_release_order(facts):
        case "newer" | "unavailable" as order:
            if corroborating:
                return _supported(gates + corroborating, notices, limitations)
            # Both states leave an open-ended gate unproven, but they are not the same
            # finding and must not share a cause. `newer` is a fact the server read: the
            # counterpart shipped after the declaration, so a later declaring release is a
            # question that could answer differently. `unavailable` is the absence of that
            # fact - a publication date was missing, nothing was ordered, and re-asking
            # about a newer release would return this same cause forever. Reporting them
            # as one would publish the ordering claim in the case where it was never made.
            ceiling_cause: UnprovenKind = (
                "open_upper_bound" if order == "newer" else "release_order_unavailable"
            )
            return _unknown(
                "insufficient_evidence",
                notices,
                limitations,
                # The satisfied gates *are* the open-ended ranges, so they are the evidence
                # a caller has to read to see why nothing here amounts to a support statement.
                [
                    UnprovenClaim(kind=ceiling_cause, evidence_ids=gates),
                    *buckets.causes,
                ],
            )
        case "not_newer":
            pass
        case never:
            assert_never(never)

    match _lower_bound_check(facts):
        case "stale":
            # The mirror image of the open ceiling: a runtime already dead at release time
            # was no more verified by the author than one that did not yet exist.
            floor_cause: UnprovenClaim | None = UnprovenClaim(
                kind="stale_lower_bound", evidence_ids=gates
            )
        case "uncheckable":
            # The gate is satisfied and open-ended, and the source that would say whether
            # the counterpart was already dead could not be read. Saying `supported` here
            # would publish a conclusion that rests on a lookup the server never made.
            floor_cause = UnprovenClaim(
                kind="lifecycle_unavailable", evidence_ids=gates
            )
        case "not_stale":
            floor_cause = None
        case never:
            assert_never(never)

    if floor_cause is None:
        return _supported(gates, notices, limitations)
    if corroborating:
        # Direct positive evidence about this exact version does not depend on the floor
        # rule, so it settles the question either way.
        return _supported(gates + corroborating, notices, limitations)
    return _unknown(
        "insufficient_evidence",
        notices,
        limitations,
        [floor_cause, *buckets.causes],
    )


def _step_six(
    relation: ResolvedRelation,
    buckets: _Buckets,
    facts: ReleaseFacts,
    notices: Sequence[Notice],
    limitations: Sequence[Limitation],
) -> Verdict:
    bounded = _bounded_includes(buckets)
    if bounded:
        return _supported(bounded, notices, limitations)

    if buckets.open_includes:
        # Tier C may corroborate an open statement exactly as it corroborates an open gate,
        # and the rules that decide whether it must are the same ones.
        return _settle_open_range(
            buckets.open_includes,
            buckets.corroborates,
            buckets,
            facts,
            notices,
            limitations,
        )

    if buckets.corroborates:
        # Absolute rule 3 of 03, expressed as an outcome: tier C alone never carries a
        # verdict, however many positive labels it enumerates. Any indeterminate claims
        # ride along rather than being dropped - this branch outranks them, but they are
        # equally part of why the question stayed open.
        return _unknown(
            "insufficient_evidence",
            notices,
            limitations,
            [
                UnprovenClaim(kind="tier_c_only", evidence_ids=buckets.corroborates),
                *buckets.causes,
            ],
        )

    if buckets.indeterminate:
        # Every indeterminate classification produces a cause, so this list is non-empty
        # and `Unknown` accepts it. An empty one would raise rather than ship a bare
        # "insufficient_evidence" the caller cannot act on.
        return _unknown("insufficient_evidence", notices, limitations, buckets.causes)

    if relation.rule.declares_dependency and facts.declaring_dependencies_recorded:
        # "These two packages are unrelated" is a different answer than "nothing was
        # found", and 04 keeps them apart because they lead to opposite user advice. Only
        # a recorded dependency list can show the first; an unrecorded one is the second.
        return _unknown("no_declared_relationship", notices, limitations)

    return _unknown("evidence_not_found", notices, limitations)


def _without_unproven_support(
    verdict: Verdict,
    buckets: _Buckets,
    notices: Sequence[Notice],
    limitations: Sequence[Limitation],
) -> Verdict:
    """Withdraw a ``supported`` that a conditional gate contradicts somewhere.

    Steps 5 and 6 read only the unconditional evidence, which is right for deciding but
    not for *claiming*: ``supported`` says the pair works, with no environment attached.
    When another declaration about the same target rejects the version under a marker
    or an extra, that claim is false wherever the condition holds, and the server cannot
    tell whether the caller's environment is one of them. The verdict therefore stays
    open, and the blocking declarations are named as what left it open.

    ``unsupported`` and ``unknown`` pass through untouched: neither asserts anything a
    conditional rejection could contradict.
    """
    if not buckets.support_blockers or not isinstance(verdict, Supported):
        return verdict
    return _unknown(
        "insufficient_evidence", notices, limitations, buckets.support_blockers
    )


# --------------------------------------------------------------------------------------
# The decision procedure
# --------------------------------------------------------------------------------------


def evaluate(evaluation: EvaluationInput) -> Verdict:
    """Decide one exact-version pair. Total over every valid :class:`EvaluationInput`."""
    relation = evaluation.relation
    facts = evaluation.facts
    notices = _release_state_notices(relation, facts)
    limitations = list(coverage_limitations(evaluation.lookups))

    # Step 0. Failure is checked before absence: reporting "no such release" while a
    # required source never answered would turn a failed lookup into a factual claim.
    if any(
        check.outcome == "failed" and check.required for check in evaluation.lookups
    ):
        return _unknown("lookup_failed", notices, limitations)
    if not (
        evaluation.declaring_release_found and evaluation.declared_about_release_found
    ):
        return _unknown("release_not_found", notices, limitations)

    # Step 1.
    buckets = _classify_all(evaluation.claims, version_of(relation.declared_about))
    limitations.extend(Limitation(code) for code in buckets.limitations)
    if relation.rule.declares_dependency and not facts.declaring_dependencies_recorded:
        limitations.append(Limitation("dependency_metadata_unrecorded"))

    # Step 2. A violated gate is a mechanical fact, not an opinion, so it outranks any
    # statement to the contrary - which is preserved in a notice rather than suppressed.
    if buckets.gate_violated:
        if buckets.stated_includes:
            notices.append(
                Notice(
                    "gate_contradicts_statement",
                    evidence_ids=_dedup(
                        buckets.gate_violated + buckets.stated_includes
                    ),
                )
            )
        return _unsupported(buckets.gate_violated, notices, limitations)

    # Step 3. Only tier B against tier B is a conflict the server refuses to resolve.
    if buckets.stated_includes and buckets.stated_excludes:
        return _unknown("conflicting_evidence", notices, limitations)

    # Step 4.
    if buckets.stated_excludes:
        return _unsupported(buckets.stated_excludes, notices, limitations)

    # Steps 5 and 6.
    if buckets.gate_satisfied:
        decided = _step_five(buckets, facts, notices, limitations)
    elif not buckets.gate_violated:
        decided = _step_six(relation, buckets, facts, notices, limitations)
    else:  # pragma: no cover - unreachable by construction
        # Step 7. Steps 0-6 exhaust every combination a valid input can produce, so
        # arriving here means a constructor let through a state it should have rejected.
        # That is a server defect and is surfaced as a tool error, never as `unknown`.
        raise InvariantViolation(
            "the decision procedure fell through every documented step"
        )
    return _without_unproven_support(decided, buckets, notices, limitations)
