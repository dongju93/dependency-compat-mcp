"""Domain values -> public response models (03 [6]).

Two jobs live here and nowhere else.

**Renumbering.** Adapters mint stable internal evidence ids (``pypi:requires_python``,
``npm:engines.node``) so their output is deterministic and diffable. The public response
uses ``evidence-1``, ``evidence-2``, ... in the 04 order. Doing the
renumbering in one place means the ids in ``verdict_evidence_ids``, ``notices[]`` and
``constraints[]`` cannot drift apart from the catalogue.

**Pruning.** 04 says the catalogue holds "only the sources actually used in this response".
The caller passes the set of ids the response references; anything else is dropped rather
than shipped as decoration.

Reference integrity is then re-checked by the models themselves. If assembly produced a
dangling id the model raises, and the MCP layer turns that into a tool error - never into a
quiet ``unknown`` (03 step 7).
"""

from collections.abc import Iterable, Mapping
from typing import assert_never

from dependency_compat_mcp.contracts.outputs import (
    CheckCompatibilityResult,
    ConditionalClaimOut,
    ConditionOut,
    ConstraintOut,
    ContextAvailableResult,
    ContextUnknownResult,
    DecidedMarkerOut,
    DecisionCauseOut,
    EolOut,
    EolPublishedOut,
    EolUnavailableOut,
    EolUnpublishedOut,
    EvidenceOut,
    FetchedProvenanceOut,
    GetCompatibilityContextResult,
    LifecycleOut,
    LimitationOut,
    MarkerGuardOut,
    NarrativeEvidenceOut,
    NoticeOut,
    OpenUpperBoundOut,
    RelationOut,
    ResolvedRelationOut,
    SourceCheckOut,
    SupportedResult,
    TargetIdOut,
    TargetOut,
    UnconditionalOut,
    UnknownResult,
    UnprovenClaimOut,
    UnsupportedRelationOut,
    UnsupportedResult,
    VersionConstraintEvidenceOut,
)
from dependency_compat_mcp.domain.claims import (
    EolPublished,
    EolUnavailable,
    EolUnpublished,
    Evidence,
    EvidenceId,
    Fetched,
    MarkerCondition,
    NarrativeEvidence,
    SourceCheck,
    VersionConstraintEvidence,
    evidence_sort_key,
    official_day,
    source_check_sort_key,
)
from dependency_compat_mcp.domain.context import (
    ContextAvailable,
    ContextConstraint,
    ContextOutcome,
    ContextUnknown,
    ReleaseLifecycle,
    RuntimeEol,
)
from dependency_compat_mcp.domain.diagnostics import (
    ConditionalClaim,
    DecisionCause,
    Limitation,
    Notice,
    UnprovenClaim,
    cause_evidence_ids,
)
from dependency_compat_mcp.domain.errors import InvariantViolation
from dependency_compat_mcp.domain.evaluate import (
    Supported,
    Unknown,
    Unsupported,
    Verdict,
)
from dependency_compat_mcp.domain.relations import (
    RelationResolution,
    ResolvedRelation,
    UnsupportedRelation,
)
from dependency_compat_mcp.domain.targets import (
    NpmTarget,
    PyPITarget,
    Target,
    TargetId,
    name_of,
    namespace_of,
    version_of,
)

__all__ = [
    "build_check_result",
    "build_context_result",
    "condition_out",
    "target_out",
]


def target_out(target: Target) -> TargetOut:
    """The canonical identity actually evaluated - never a nearby release."""
    return TargetOut(
        namespace=namespace_of(target),
        name=str(name_of(target)),
        version=str(version_of(target)),
        extras=(
            sorted(str(extra) for extra in target.extras)
            if isinstance(target, PyPITarget) and target.extras is not None
            else None
        ),
        environment=(
            dict(target.environment)
            if isinstance(target, PyPITarget | NpmTarget)
            and target.environment is not None
            else None
        ),
    )


def _target_id_out(identity: TargetId) -> TargetIdOut:
    return TargetIdOut(namespace=identity.namespace, name=str(identity.name))


def _provenance_out(provenance: Fetched) -> FetchedProvenanceOut:
    return FetchedProvenanceOut(retrieved_at=provenance.retrieved_at)


def _relation_out(resolution: RelationResolution) -> RelationOut:
    match resolution:
        case ResolvedRelation(
            rule=rule,
            direction=direction,
            declaring=declaring,
            declared_about=declared_about,
        ):
            return ResolvedRelationOut(
                rule=rule.name,
                direction=direction,
                declaring=target_out(declaring),
                declared_about=target_out(declared_about),
            )
        case UnsupportedRelation(subject=subject, counterpart=counterpart):
            return UnsupportedRelationOut(
                subject=target_out(subject), counterpart=target_out(counterpart)
            )
        case _:
            assert_never(resolution)


def _renumber(
    catalogue: Iterable[Evidence], referenced: Iterable[EvidenceId]
) -> tuple[tuple[EvidenceOut, ...], Mapping[EvidenceId, str]]:
    """Prune to what the response references, order it stably, and assign public ids."""
    wanted = set(referenced)
    by_id: dict[EvidenceId, Evidence] = {}
    for item in catalogue:
        if item.id in wanted:
            by_id[item.id] = item

    missing = sorted(wanted - by_id.keys())
    if missing:
        # A reference with no source behind it is a server defect, not bad external data.
        raise InvariantViolation(
            f"response references evidence that was never collected: {', '.join(missing)}"
        )

    ordered = sorted(by_id.values(), key=evidence_sort_key)
    mapping = {
        item.id: f"evidence-{index}" for index, item in enumerate(ordered, start=1)
    }
    return tuple(_evidence_out(item, mapping[item.id]) for item in ordered), mapping


def _evidence_out(evidence: Evidence, public_id: str) -> EvidenceOut:
    match evidence:
        case VersionConstraintEvidence():
            return VersionConstraintEvidenceOut(
                id=public_id,
                source_type=evidence.source_type,
                title=evidence.title,
                url=evidence.url,
                substantiates=evidence.substantiates,
                expression=evidence.expression,
                scheme=evidence.scheme,
                provenance=_provenance_out(evidence.provenance),
            )
        case NarrativeEvidence():
            return NarrativeEvidenceOut(
                id=public_id,
                source_type=evidence.source_type,
                title=evidence.title,
                url=evidence.url,
                substantiates=evidence.substantiates,
                provenance=_provenance_out(evidence.provenance),
            )
        case _:
            assert_never(evidence)


def _notices_out(
    notices: Iterable[Notice], mapping: Mapping[EvidenceId, str]
) -> tuple[NoticeOut, ...]:
    return tuple(
        NoticeOut(
            code=notice.code,
            evidence_ids=tuple(
                mapping[identifier] for identifier in notice.evidence_ids
            ),
            detail=notice.detail,
        )
        for notice in notices
    )


def _limitations_out(limitations: Iterable[Limitation]) -> tuple[LimitationOut, ...]:
    return tuple(LimitationOut(code=limitation.code) for limitation in limitations)


def condition_out(condition: MarkerCondition | None) -> ConditionOut:
    """Project a claim's marker onto the public condition union.

    The four ``decidability`` values map onto three shapes rather than being flattened to
    "has a marker or not": a caller has to be able to tell "no marker" from "a marker that
    evaluates to false for everyone", and neither of those is "a marker I must decide".
    """
    if condition is None:
        return UnconditionalOut()
    match condition.decidability:
        case "environment_dependent":
            return MarkerGuardOut(
                kind="environment_marker",
                expression=condition.expression,
                variables=condition.variables,
            )
        case "extra_guarded":
            return MarkerGuardOut(
                kind="extra_marker",
                expression=condition.expression,
                variables=condition.variables,
            )
        case "always_true":
            return DecidedMarkerOut(expression=condition.expression, holds=True)
        case "always_false":
            return DecidedMarkerOut(expression=condition.expression, holds=False)
        case never:
            assert_never(never)


def _causes_out(
    causes: Iterable[DecisionCause],
    mapping: Mapping[EvidenceId, str],
    *,
    latest_declaring_version: str | None = None,
    declaring_is_latest: bool = False,
) -> tuple[DecisionCauseOut, ...]:
    out: list[DecisionCauseOut] = []
    for cause in causes:
        public_ids = tuple(mapping[i] for i in cause_evidence_ids(cause))
        match cause:
            case ConditionalClaim(condition=condition, range_reading=reading):
                out.append(
                    ConditionalClaimOut(
                        condition=MarkerGuardOut(
                            kind=condition.kind,
                            expression=condition.expression,
                            variables=condition.variables,
                        ),
                        evidence_ids=public_ids,
                        range_reading=reading,
                    )
                )
            case UnprovenClaim(kind=kind):
                match kind:
                    case "open_upper_bound":
                        out.append(
                            OpenUpperBoundOut(
                                evidence_ids=public_ids,
                                next_actions=(
                                    ()
                                    if declaring_is_latest
                                    else ("check_newer_declaring_release",)
                                ),
                                latest_declaring_version=latest_declaring_version,
                            )
                        )
                    case (
                        "release_order_unavailable"
                        | "stale_lower_bound"
                        | "lifecycle_unavailable"
                        | "tier_c_only"
                        | "claim_outside_range"
                        | "uncomparable_claim"
                        | "declared_without_range"
                    ):
                        out.append(
                            UnprovenClaimOut(
                                kind=kind,
                                evidence_ids=public_ids,
                                position=cause.position,
                            )
                        )
                    case never:
                        assert_never(never)
            case _:
                assert_never(cause)
    return tuple(out)


def _sources_out(sources: Iterable[SourceCheck]) -> tuple[SourceCheckOut, ...]:
    return tuple(
        SourceCheckOut(
            source=check.source,
            target=target_out(check.target),
            role=check.role,
            required=check.required,
            outcome=check.outcome,
            detail=check.detail,
        )
        for check in sorted(sources, key=source_check_sort_key)
    )


def build_check_result(
    *,
    subject: Target,
    counterpart: Target,
    resolution: RelationResolution,
    verdict: Verdict,
    summary: str,
    evidence: Iterable[Evidence],
    referenced_evidence_ids: Iterable[EvidenceId],
    sources: Iterable[SourceCheck],
    latest_declaring_version: str | None = None,
    declaring_is_latest: bool = False,
) -> CheckCompatibilityResult:
    """Assemble a ``check_compatibility`` response from domain values.

    ``referenced_evidence_ids`` is the union of the verdict's own evidence, every notice's
    evidence, every decision cause's evidence, and the evidence behind the claims that were
    considered. Including the last group is what lets an ``unknown / conflicting_evidence``
    return *both* sides of the conflict, which 04 requires.
    """
    catalogue = list(evidence)
    notices = tuple(verdict.notices)
    referenced = set(referenced_evidence_ids)
    for notice in notices:
        referenced.update(notice.evidence_ids)
    match verdict:
        case (
            Supported(verdict_evidence_ids=ids) | Unsupported(verdict_evidence_ids=ids)
        ):
            referenced.update(ids)
        case Unknown(causes=causes):
            for cause in causes:
                referenced.update(cause_evidence_ids(cause))
        case _:
            assert_never(verdict)

    evidence_out, mapping = _renumber(catalogue, referenced)
    shared = {
        "subject": target_out(subject),
        "counterpart": target_out(counterpart),
        "relation": _relation_out(resolution),
        "summary": summary,
        "evidence": evidence_out,
        "notices": _notices_out(notices, mapping),
        "limitations": _limitations_out(verdict.limitations),
        "sources_checked": _sources_out(sources),
    }

    match verdict:
        case Supported(verdict_evidence_ids=ids):
            return CheckCompatibilityResult(
                SupportedResult(
                    verdict_evidence_ids=tuple(mapping[i] for i in ids), **shared
                )
            )
        case Unsupported(verdict_evidence_ids=ids):
            return CheckCompatibilityResult(
                UnsupportedResult(
                    verdict_evidence_ids=tuple(mapping[i] for i in ids), **shared
                )
            )
        case Unknown(reason=reason, causes=causes):
            return CheckCompatibilityResult(
                UnknownResult(
                    reason=reason,
                    decision_causes=_causes_out(
                        causes,
                        mapping,
                        latest_declaring_version=latest_declaring_version,
                        declaring_is_latest=declaring_is_latest,
                    ),
                    **shared,
                )
            )
        case _:
            assert_never(verdict)


def _constraint_out(
    constraint: ContextConstraint, mapping: Mapping[EvidenceId, str]
) -> ConstraintOut:
    return ConstraintOut(
        relation=constraint.relation,
        counterpart=_target_id_out(constraint.counterpart),
        version_expression=constraint.version_expression,
        version_scheme=constraint.version_scheme,
        condition=condition_out(constraint.condition),
        explanation=constraint.explanation,
        evidence_ids=tuple(mapping[i] for i in constraint.evidence_ids),
    )


def _eol_out(eol: RuntimeEol) -> EolOut:
    match eol:
        case EolPublished(at=at):
            return EolPublishedOut(at=official_day(at))
        case EolUnpublished():
            return EolUnpublishedOut()
        case EolUnavailable(detail=detail):
            return EolUnavailableOut(detail=detail)
        case _:
            assert_never(eol)


def _lifecycle_out(lifecycle: ReleaseLifecycle) -> LifecycleOut:
    return LifecycleOut(
        released_at=official_day(lifecycle.released_at),
        end_of_life=_eol_out(lifecycle.eol),
    )


def build_context_result(
    *,
    target: Target,
    outcome: ContextOutcome,
    summary: str,
    evidence: Iterable[Evidence],
    sources: Iterable[SourceCheck],
) -> GetCompatibilityContextResult:
    """Assemble a ``get_compatibility_context`` response from domain values.

    ``ContextUnknown`` has no ``constraints`` or ``lifecycle`` field at all - that is the
    point of the sum type - so they are read only inside the branch where they exist.
    Reading them up front would have made the "no material at all" path the one that
    crashes.
    """
    constraints: tuple[ContextConstraint, ...] = ()
    lifecycle: ReleaseLifecycle | None = None
    match outcome:
        case ContextAvailable():
            constraints = outcome.constraints
            lifecycle = outcome.lifecycle
        case ContextUnknown():
            pass
        case _:
            assert_never(outcome)

    referenced: set[EvidenceId] = set()
    for constraint in constraints:
        referenced.update(constraint.evidence_ids)
    for notice in outcome.notices:
        referenced.update(notice.evidence_ids)

    evidence_out, mapping = _renumber(evidence, referenced)
    shared = {
        "target": target_out(target),
        "summary": summary,
        "constraints": tuple(
            _constraint_out(constraint, mapping) for constraint in constraints
        ),
        "lifecycle": None if lifecycle is None else _lifecycle_out(lifecycle),
        "notices": _notices_out(outcome.notices, mapping),
        "limitations": _limitations_out(outcome.limitations),
        "sources_checked": _sources_out(sources),
        "evidence": evidence_out,
    }

    match outcome:
        case ContextAvailable():
            return GetCompatibilityContextResult(ContextAvailableResult(**shared))
        case ContextUnknown(reason=reason):
            return GetCompatibilityContextResult(
                ContextUnknownResult(reason=reason, **shared)
            )
        case _:
            assert_never(outcome)
