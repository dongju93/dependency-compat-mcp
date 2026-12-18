"""Application service: the only place where I/O meets the pure decision procedure.

The pipeline of 03 runs here, in its documented order and with its documented purity
boundary::

    parse (02)  ->  resolve relation  ->  collect  ->  normalise  ->  evaluate  ->  assemble
       pure            pure               I/O          parsing        pure         pure

Three properties are the reason this module exists at all rather than being folded into
the MCP layer:

* **An unsupported relation costs nothing.** When no rule applies, the request ends before
  a single socket is opened, and the response says so.
* **Lookups are structured.** Both sides are fetched inside one ``asyncio.TaskGroup``, so a
  failure cancels its sibling and no task outlives the call.
* **What the server says it checked is what the verdict was computed from.** The same
  ``SourceCheck`` values are handed to ``evaluate`` and serialised as ``sources_checked``,
  one row per lookup rather than one per source. An earlier version merged rows by source
  and kept the worst outcome; on a ``pypi x pypi`` comparison that turned two lookups of
  ``pypi_json`` into a single row from which the caller could not tell which release had
  actually been confirmed to exist.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final, Literal, assert_never

from dependency_compat_mcp.adapters.npm import (
    NpmAdapter,
    PublishTimes,
    PublishTimesFailed,
    PublishTimesLookup,
)
from dependency_compat_mcp.adapters.protocol import (
    BundledDependency,
    CoreMetadata,
    CoreMetadataFailed,
    CoreMetadataLookup,
    CoreMetadataRef,
    LatestRelease,
    LatestReleaseFailed,
    LatestReleaseLookup,
    LookupFailed,
    ReleaseDocument,
    ReleaseLookup,
    ReleaseNotFound,
    select_claims,
)
from dependency_compat_mcp.adapters.pypi import (
    PyPIAdapter,
    project_page_url,
    with_core_metadata,
)
from dependency_compat_mcp.adapters.runtimes import (
    RuntimeIndexLookup,
    RuntimeLifecycle,
    RuntimeLifecycleLookup,
    RuntimeReleaseAbsent,
    RuntimeReleaseAdapter,
    RuntimeReleaseFound,
    RuntimeReleaseUnavailable,
    RuntimeSourceFailed,
    index_check,
    index_source_id,
    lifecycle_check,
    lifecycle_source_id,
    select_eol,
    select_release,
)
from dependency_compat_mcp.contracts.assembly import (
    build_check_result,
    build_context_result,
)
from dependency_compat_mcp.contracts.outputs import (
    CheckCompatibilityResult,
    GetCompatibilityContextResult,
)
from dependency_compat_mcp.domain import versions
from dependency_compat_mcp.domain.claims import (
    Claim,
    CompatibilityStatement,
    Corroboration,
    DeprecatedInfo,
    EolNotApplicable,
    EolPublished,
    EolStatus,
    EolUnavailable,
    EolUnpublished,
    Evidence,
    EvidenceId,
    Fetched,
    InstallationGate,
    LookupOutcome,
    LookupRole,
    NarrativeEvidence,
    ReleaseFacts,
    SourceCheck,
    SourceId,
    VersionConstraintEvidence,
    YankedInfo,
    claim_evidence_id,
)
from dependency_compat_mcp.domain.context import (
    ContextConstraint,
    ContextInput,
    ReleaseLifecycle,
    RuntimeEol,
    build_context,
)
from dependency_compat_mcp.domain.diagnostics import (
    Notice,
    NoticeCode,
    cause_kind,
    sorted_notices,
)
from dependency_compat_mcp.domain.errors import InvariantViolation
from dependency_compat_mcp.domain.evaluate import (
    EvaluationInput,
    Supported,
    Unknown,
    Unsupported,
    Verdict,
    evaluate,
    release_state_notices,
)
from dependency_compat_mcp.domain.relations import (
    ResolvedRelation,
    UnsupportedRelation,
    resolve_relation,
)
from dependency_compat_mcp.domain.summaries import summarise_context, summarise_verdict
from dependency_compat_mcp.domain.targets import (
    CanonicalName,
    NodeRuntimeTarget,
    NpmTarget,
    PyPITarget,
    PythonRuntimeTarget,
    Target,
    TargetId,
    name_of,
    namespace_of,
    parse_npm_name,
    shares_runtime_name,
    version_of,
)
from dependency_compat_mcp.domain.wheels import cpython_coverage, fits_cpython
from dependency_compat_mcp.infra.cache import TtlCache
from dependency_compat_mcp.infra.http import DEFAULT_REQUEST_BUDGET, HttpxJsonFetcher
from dependency_compat_mcp.infra.singleflight import SingleFlight

__all__ = ["DEFAULT_CACHE_TTL_SECONDS", "CompatibilityService"]

logger = logging.getLogger(__name__)

DEFAULT_CACHE_TTL_SECONDS: Final = 900.0

# One registry document per exact release; one runtime document per official source. The
# runtime documents answer every version, so they are keyed by source alone - a per-version
# key would re-fetch the same 300 KB index for each release asked about.
type ReleaseCacheKey = tuple[SourceId, str, str, str]
# Two release indexes and two support schedules; nothing else can enter these caches.
_RUNTIME_CACHE_ENTRIES: Final = 2

# How long an answer of absence may be replayed from memory. A release published a minute
# ago must not stay "not found" for the whole TTL, so a registry 404 lives this long, and a
# cached document that does not list the release asked about is read again - at most once
# per document in this window, so a stream of questions about versions that do not exist
# cannot turn every request into a fresh download.
ABSENCE_RECHECK_SECONDS: Final = 60.0


@dataclass(frozen=True, slots=True)
class _Collected:
    """Everything one side of a comparison contributed.

    ``eol`` is a four-way status rather than an optional date: a registry package has no
    support lifecycle, a runtime line may have none published, and the schedule may simply
    not have been readable. Only the last of those may block a decided verdict, so the
    three must not share a representation.
    """

    document: ReleaseDocument | None
    released_at: datetime | None
    eol: EolStatus
    yanked: YankedInfo | None
    found: bool
    checks: tuple[SourceCheck, ...]
    deprecated: DeprecatedInfo | None = None
    # When the support schedule behind `eol` was read, for a runtime side that read one.
    eol_as_of: datetime | None = None


@dataclass(slots=True)
class _RuntimeProgress:
    """The runtime release index, held from the moment it answers until the call ends.

    A runtime side reads two documents concurrently and only one of them is required. If
    the call-level budget expires while the *optional* schedule is still in flight, the
    index has already answered and its answer is already a fact the request paid for.
    Letting it die with the cancelled task would report the *required* lookup as ``failed``
    and produce ``unknown / lookup_failed`` about a release whose existence and publication
    date the server had in fact confirmed - the one outcome the optional/required split
    exists to prevent.

    A mutable cell rather than a return value, because after cancellation there is no
    return value left to read. Written only where a lifecycle lookup was actually opened,
    so a set ``index`` *means* "the required document answered and only the optional
    schedule was outstanding" - the timeout path cannot then name a source that was never
    opened.
    """

    index: RuntimeIndexLookup | None = None


@dataclass
class CompatibilityService:
    """Owns the adapters and the caches for the process' lifetime.

    Nothing here is bound to a connection or a session: 01 requires each request to be
    self-contained, so shared state is owned by this application object with an explicit
    key and its own lifetime.

    The server holds no compatibility facts of its own. Everything it answers with is
    fetched from an official source for the request that needed it, so the only state
    between requests is a bounded, time-limited cache of those documents.
    """

    pypi: PyPIAdapter
    npm: NpmAdapter
    runtimes: RuntimeReleaseAdapter
    fetcher: HttpxJsonFetcher | None = None
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS
    request_budget_seconds: float = DEFAULT_REQUEST_BUDGET
    # Elapsed-time source for every cache; monotonic, and replaceable only by tests.
    clock: Callable[[], float] = time.monotonic
    _cache: TtlCache[ReleaseCacheKey, ReleaseLookup] = field(init=False, repr=False)
    _index_cache: TtlCache[SourceId, RuntimeIndexLookup] = field(init=False, repr=False)
    _lifecycle_cache: TtlCache[SourceId, RuntimeLifecycleLookup] = field(
        init=False, repr=False
    )
    # One in-flight lookup per document, shared by every concurrent request for it.
    _release_flights: SingleFlight[ReleaseCacheKey, ReleaseLookup] = field(
        init=False, repr=False
    )
    _index_flights: SingleFlight[SourceId, RuntimeIndexLookup] = field(
        init=False, repr=False
    )
    _lifecycle_flights: SingleFlight[SourceId, RuntimeLifecycleLookup] = field(
        init=False, repr=False
    )
    # npm publication instants, keyed by package name: one packument answers every version.
    _publish_time_cache: TtlCache[str, PublishTimes] = field(init=False, repr=False)
    _publish_time_flights: SingleFlight[str, PublishTimesLookup] = field(
        init=False, repr=False
    )
    # PyPI's latest-release pointer, keyed by project name. npm's comes with the packument.
    _pypi_latest_cache: TtlCache[str, LatestRelease] = field(init=False, repr=False)
    _pypi_latest_flights: SingleFlight[str, LatestReleaseLookup] = field(
        init=False, repr=False
    )
    # Wheel core metadata, keyed by file URL. A published file never changes.
    _core_metadata_cache: TtlCache[str, CoreMetadata] = field(init=False, repr=False)
    _core_metadata_flights: SingleFlight[str, CoreMetadataLookup] = field(
        init=False, repr=False
    )
    # Documents re-read because they lacked a release, keyed like their own caches.
    _rechecked: TtlCache[str, bool] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.request_budget_seconds <= 0:
            raise ValueError("request_budget_seconds must be positive.")
        self._cache = TtlCache(ttl_seconds=self.cache_ttl_seconds, clock=self.clock)
        self._index_cache = TtlCache(
            ttl_seconds=self.cache_ttl_seconds,
            clock=self.clock,
            max_entries=_RUNTIME_CACHE_ENTRIES,
        )
        self._lifecycle_cache = TtlCache(
            ttl_seconds=self.cache_ttl_seconds,
            clock=self.clock,
            max_entries=_RUNTIME_CACHE_ENTRIES,
        )
        self._release_flights = SingleFlight()
        self._index_flights = SingleFlight()
        self._lifecycle_flights = SingleFlight()
        self._publish_time_cache = TtlCache(
            ttl_seconds=self.cache_ttl_seconds, clock=self.clock
        )
        self._publish_time_flights = SingleFlight()
        self._pypi_latest_cache = TtlCache(
            ttl_seconds=self.cache_ttl_seconds, clock=self.clock
        )
        self._pypi_latest_flights = SingleFlight()
        self._core_metadata_cache = TtlCache(
            ttl_seconds=self.cache_ttl_seconds, clock=self.clock
        )
        self._core_metadata_flights = SingleFlight()
        self._rechecked = TtlCache(ttl_seconds=self._absence_ttl(), clock=self.clock)

    def _absence_ttl(self) -> float:
        return min(ABSENCE_RECHECK_SECONDS, self.cache_ttl_seconds)

    def _may_recheck(self, document_key: str) -> bool:
        """Claim this window's one re-read of a document that lacked a release."""
        if self._rechecked.get(document_key) is not None:
            return False
        self._rechecked.set(document_key, True)
        return True

    # ----------------------------------------------------------------------------------
    # check_compatibility
    # ----------------------------------------------------------------------------------

    async def check_compatibility(
        self, subject: Target, counterpart: Target
    ) -> CheckCompatibilityResult:
        """Answer the directed question of 02, or say honestly that it cannot be answered."""
        resolution = resolve_relation(subject, counterpart)
        match resolution:
            case UnsupportedRelation():
                return self._relation_not_supported(subject, counterpart, resolution)
            case ResolvedRelation():
                return await self._check_resolved(resolution)
            case _:
                assert_never(resolution)

    def _relation_not_supported(
        self,
        subject: Target,
        counterpart: Target,
        resolution: UnsupportedRelation,
    ) -> CheckCompatibilityResult:
        """End the request without any lookup (03 [2]).

        ``sources_checked`` comes back empty, and that emptiness is the record. A previous
        version emitted one ``skipped`` row per known source id; once a check names the
        target it was made for, those rows would have had to name a target no lookup was
        ever planned for, inventing the very fact the list exists to report. Emptiness is
        unambiguous instead: ``UnknownResult`` refuses to be built with an empty
        ``sources_checked`` under any other reason.
        """
        # No limitations: nothing was left unverified, because nothing needed verifying.
        verdict = Unknown(reason="relation_not_supported", notices=(), limitations=())
        return build_check_result(
            subject=subject,
            counterpart=counterpart,
            resolution=resolution,
            verdict=verdict,
            summary=summarise_verdict(verdict=verdict, resolution=resolution),
            evidence=(),
            referenced_evidence_ids=(),
            sources=(),
        )

    async def _check_resolved(
        self, relation: ResolvedRelation
    ) -> CheckCompatibilityResult:
        deadline = asyncio.get_running_loop().time() + self.request_budget_seconds
        declaring_side, declared_side = await self._collect_both(
            relation.declaring, relation.declared_about
        )
        if isinstance(relation.declared_about, PyPITarget):
            # Only a requirement on another project reads the dependency list.
            declaring_side = await self._with_core_metadata(
                declaring_side, relation.declaring, "declaring", deadline
            )
        verdict = self._evaluate(relation, declaring_side, declared_side)
        if _waits_on_release_order(verdict):
            # Only now is the packument worth its size: the verdict is decided except for
            # which release came first, and an npm side is the one missing its date.
            declaring_side, declared_side = await self._add_publish_times(
                relation, declaring_side, declared_side, deadline
            )
            verdict = self._evaluate(relation, declaring_side, declared_side)
        latest: str | None = None
        no_newer = False
        if _has_open_upper_bound(verdict):
            # Only an open upper bound sends the caller to a newer declaring release, so
            # only then is the pointer to the newest one worth a request.
            latest, no_newer, check = await self._latest_declaring(
                relation.declaring, deadline
            )
            if check is not None:
                declaring_side = replace(
                    declaring_side, checks=(*declaring_side.checks, check)
                )
                # Re-derived so a failed optional row is reported as a coverage
                # limitation like every other one; the decision itself cannot move,
                # because no claim or fact changed.
                verdict = self._evaluate(relation, declaring_side, declared_side)
        if isinstance(verdict, Unknown) and verdict.reason == "release_not_found":
            # The caller's next move is to correct an argument, and the summary alone
            # cannot say whether the version or the whole package name is wrong.
            declaring_side, declared_side, missing = await self._look_up_missing(
                relation, declaring_side, declared_side, deadline
            )
            verdict = self._evaluate(relation, declaring_side, declared_side)
            verdict = replace(
                verdict, notices=sorted_notices((*verdict.notices, *missing))
            )
        if _looks_for_reverse_declaration(verdict):
            # The counterpart's list is where a reverse declaration is looked for, so it
            # is worth completing only when the subject's own list settled nothing.
            declared_side = await self._with_core_metadata(
                declared_side, relation.declared_about, "declared_about", deadline
            )
            # Re-derived so a failed optional row is reported as a coverage limitation,
            # as for the latest-release pointer; the decision itself cannot move.
            verdict = self._evaluate(relation, declaring_side, declared_side)
        verdict, reverse_evidence = _note_reverse_declaration(
            verdict, relation, declaring_side, declared_side
        )
        verdict = _note_runtime_lookalike(verdict, relation)
        verdict = _note_same_package(verdict, relation)
        verdict = _note_engines_node_mismatch(verdict, relation, declaring_side)
        verdict = _note_engines_node_undeclared(verdict, relation, declaring_side)
        verdict, wheel_evidence = _note_wheel_coverage(
            verdict, relation, declaring_side
        )
        verdict, alias_evidence = _note_aliased_copy(
            verdict,
            relation,
            declaring_side,
            taken={item.id for item in (*reverse_evidence, *wheel_evidence)},
        )
        verdict, peer_evidence = _note_unranged_optional_peer(
            verdict, relation, declaring_side
        )
        verdict, dev_evidence = _note_dev_dependency(verdict, relation, declaring_side)
        verdict, bundled_evidence = _note_bundled_copy(
            verdict, relation, declaring_side
        )
        verdict = _note_prerelease_exclusion(verdict, relation, declaring_side)
        verdict = _note_nested_copy(verdict, relation, declaring_side)
        verdict = _note_peer_conflict(verdict, relation, declaring_side)
        verdict = _note_resolution_conflict(verdict, relation, declaring_side)
        verdict = _note_pip_skip(verdict, relation, declaring_side)
        verdict, platform_evidence = _note_platform_restriction(verdict, declared_side)
        return self._check_result(
            relation,
            declaring_side,
            declared_side,
            verdict,
            latest,
            no_newer,
            (
                *reverse_evidence,
                *wheel_evidence,
                *alias_evidence,
                *peer_evidence,
                *dev_evidence,
                *bundled_evidence,
                *platform_evidence,
            ),
        )

    def _evaluate(
        self,
        relation: ResolvedRelation,
        declaring_side: _Collected,
        declared_side: _Collected,
    ) -> Verdict:

        claims = _selected_claims(relation, declaring_side)
        checks = (*declaring_side.checks, *declared_side.checks)

        facts = ReleaseFacts(
            declaring_released_at=declaring_side.released_at,
            declared_about_released_at=declared_side.released_at,
            declared_about_eol=declared_side.eol,
            declaring_yanked=declaring_side.yanked,
            declared_about_yanked=declared_side.yanked,
            declaring_deprecated=declaring_side.deprecated,
            declared_about_deprecated=declared_side.deprecated,
            declaring_dependencies_recorded=(
                declaring_side.document is None
                or declaring_side.document.dependencies_recorded
            ),
        )
        return evaluate(
            EvaluationInput(
                relation=relation,
                claims=claims,
                facts=facts,
                lookups=checks,
                declaring_release_found=declaring_side.found,
                declared_about_release_found=declared_side.found,
            )
        )

    def _check_result(
        self,
        relation: ResolvedRelation,
        declaring_side: _Collected,
        declared_side: _Collected,
        verdict: Verdict,
        latest: str | None = None,
        no_newer: bool = False,
        extra_evidence: tuple[Evidence, ...] = (),
    ) -> CheckCompatibilityResult:
        claims = _selected_claims(relation, declaring_side)
        evidence: list[Evidence] = [
            *(
                declaring_side.document.evidence
                if declaring_side.document is not None
                else ()
            ),
            *extra_evidence,
        ]
        checks = (*declaring_side.checks, *declared_side.checks)
        referenced: set[EvidenceId] = {claim_evidence_id(claim) for claim in claims}
        is_latest = latest is not None and no_newer
        return build_check_result(
            subject=relation.subject,
            counterpart=relation.counterpart,
            resolution=relation,
            verdict=verdict,
            summary=summarise_verdict(
                verdict=verdict,
                resolution=relation,
                declaring_is_latest=is_latest,
                declaring_found=declaring_side.found,
                declared_found=declared_side.found,
                sources=checks,
                evidence=evidence,
            ),
            evidence=evidence,
            referenced_evidence_ids=referenced,
            sources=checks,
            latest_declaring_version=latest,
            declaring_is_latest=is_latest,
        )

    async def _latest_declaring(
        self, target: Target, deadline: float
    ) -> tuple[str | None, bool, SourceCheck | None]:
        """The registry's latest release of the declaring package, whether no release at
        all is newer than ``target``, and the row saying what was read.

        Optional, like the publish-time lookup: it runs inside what is left of the call's
        budget, and a failure only leaves the pointer out. The verdict never depends on it.

        The latest pointer alone never proves that no newer release exists: npm's other
        dist-tags and PyPI's pre-releases sit above it and can be asked about by exact
        version. So "no newer release" is claimed only from a full version list - npm's
        packument ``time`` map - and never on PyPI, whose list this lookup does not read.
        """
        source: SourceId
        match target:
            case PyPITarget():
                source = self.pypi.latest_source_id
            case NpmTarget():
                source = self.npm.latest_source_id
            case _:
                # A runtime declares nothing, so it is never the declaring side here.
                return None, False, None
        no_newer = False
        try:
            async with asyncio.timeout_at(deadline):
                lookup = await self._latest_lookup(target)
                if isinstance(lookup, LatestRelease) and isinstance(target, NpmTarget):
                    times = await self._publish_times(target)
                    no_newer = isinstance(times, PublishTimes) and not (
                        versions.any_newer_semver(times.by_version, target.version)
                    )
        except TimeoutError:
            lookup = LatestReleaseFailed(detail="timeout")
        match lookup:
            case LatestRelease(version=version):
                return (
                    version,
                    no_newer,
                    SourceCheck(
                        source=source,
                        target=target,
                        role="declaring",
                        outcome="ok",
                        required=False,
                    ),
                )
            case LatestReleaseFailed(detail=detail):
                return (
                    None,
                    False,
                    SourceCheck(
                        source=source,
                        target=target,
                        role="declaring",
                        outcome="failed",
                        required=False,
                        detail=detail,
                    ),
                )
            case _:
                assert_never(lookup)

    async def _look_up_missing(
        self,
        relation: ResolvedRelation,
        declaring_side: _Collected,
        declared_side: _Collected,
        deadline: float,
    ) -> tuple[_Collected, _Collected, tuple[Notice, ...]]:
        """Run :meth:`_missing_release_pointer` for each side whose release was not found.

        Notices speak of the caller's argument order, so a reversed relation still points
        at the argument the caller has to correct.
        """
        sides: tuple[tuple[LookupRole, Target, _Collected], ...] = (
            ("declaring", relation.declaring, declaring_side),
            ("declared_about", relation.declared_about, declared_side),
        )
        missing = [
            (role, target, side) for role, target, side in sides if not side.found
        ]
        pointers = await asyncio.gather(
            *(
                self._missing_release_pointer(
                    target,
                    role=role,
                    argument="subject" if target == relation.subject else "counterpart",
                    deadline=deadline,
                )
                for role, target, _ in missing
            )
        )
        updated: dict[LookupRole, _Collected] = {
            "declaring": declaring_side,
            "declared_about": declared_side,
        }
        notices: list[Notice] = []
        for (role, _, side), (checks, notice) in zip(missing, pointers, strict=True):
            if checks:
                updated[role] = replace(side, checks=(*side.checks, *checks))
            if notice is not None:
                notices.append(notice)
        return updated["declaring"], updated["declared_about"], tuple(notices)

    async def _missing_release_pointer(
        self,
        target: Target,
        *,
        role: LookupRole,
        argument: Literal["subject", "counterpart"],
        deadline: float,
    ) -> tuple[tuple[SourceCheck, ...], Notice | None]:
        """Read the registry's latest release for a package whose release was not found.

        A 404 there means the registry has no package by that name at all; an answer means
        the package exists and only the version is wrong, and names the release to try.
        Optional like every other pointer: it runs inside what is left of the call's
        budget, a failure only leaves the notice out, and the answer stays
        ``release_not_found`` either way. A runtime has no registry entry to point at.

        npm names are case-sensitive and every name registered since 2017 is lowercase,
        so ``React`` is a different, unregistered name from ``react``. When an npm name
        with capitals is unknown, the lowercase spelling is looked up the same way and,
        if the registry has it, named in the notice's ``detail``.
        """
        if not isinstance(target, PyPITarget | NpmTarget):
            return (), None
        try:
            async with asyncio.timeout_at(deadline):
                lookup = await self._latest_lookup(target)
        except TimeoutError:
            lookup = LatestReleaseFailed(detail="timeout")
        source = (
            self.pypi.latest_source_id
            if isinstance(target, PyPITarget)
            else self.npm.latest_source_id
        )
        match lookup:
            case LatestRelease(version=version):
                check = SourceCheck(
                    source=source,
                    target=target,
                    role=role,
                    outcome="ok",
                    required=False,
                )
                if version == target.version:
                    return (check,), None
                code: NoticeCode = (
                    "subject_version_not_found"
                    if argument == "subject"
                    else "counterpart_version_not_found"
                )
                return (check,), Notice(code=code, detail=version)
            case LatestReleaseFailed(detail="not_found"):
                check = SourceCheck(
                    source=source,
                    target=target,
                    role=role,
                    outcome="not_found",
                    required=False,
                )
                code = (
                    "subject_package_not_found"
                    if argument == "subject"
                    else "counterpart_package_not_found"
                )
                spelling_check, spelling = await self._lowercase_spelling(
                    target, role=role, deadline=deadline
                )
                return (
                    (check, *spelling_check),
                    Notice(code=code, detail=spelling),
                )
            case LatestReleaseFailed(detail=detail):
                return (
                    SourceCheck(
                        source=source,
                        target=target,
                        role=role,
                        outcome="failed",
                        required=False,
                        detail=detail,
                    ),
                ), None
            case _:
                assert_never(lookup)

    async def _lowercase_spelling(
        self, target: Target, *, role: LookupRole, deadline: float
    ) -> tuple[tuple[SourceCheck, ...], str | None]:
        """The lowercase npm name, if the registry has it and the given name has capitals.

        Returns the lookup row for ``sources_checked`` and the name to suggest. Optional
        and budgeted like the pointer it extends: a failure leaves the suggestion out.
        """
        if not isinstance(target, NpmTarget):
            return (), None
        lowered = target.name.value.lower()
        if lowered == target.name.value:
            return (), None
        candidate = NpmTarget(name=parse_npm_name(lowered), version=target.version)
        try:
            async with asyncio.timeout_at(deadline):
                lookup = await self._latest_lookup(candidate)
        except TimeoutError:
            lookup = LatestReleaseFailed(detail="timeout")
        match lookup:
            case LatestRelease():
                outcome: LookupOutcome = "ok"
                detail = None
            case LatestReleaseFailed(detail="not_found"):
                outcome, detail = "not_found", None
            case LatestReleaseFailed(detail=detail):
                outcome = "failed"
            case _:
                assert_never(lookup)
        check = SourceCheck(
            source=self.npm.latest_source_id,
            target=candidate,
            role=role,
            outcome=outcome,
            required=False,
            detail=detail,
        )
        return (check,), (lowered if outcome == "ok" else None)

    async def _latest_lookup(
        self, target: PyPITarget | NpmTarget
    ) -> LatestReleaseLookup:
        if isinstance(target, NpmTarget):
            # The packument that dates npm releases also carries the `latest` dist-tag,
            # and is usually cached already by the time an open upper bound is reported.
            times = await self._publish_times(target)
            match times:
                case PublishTimesFailed(detail=detail):
                    return LatestReleaseFailed(detail=detail)
                case PublishTimes(latest=str() as latest):
                    return LatestRelease(version=latest)
                case PublishTimes():
                    return LatestReleaseFailed(detail="invalid_document")
                case _:
                    assert_never(times)
        name = str(target.name)
        cached = self._pypi_latest_cache.get(name)
        if cached is not None:
            return cached

        async def fetch_and_store() -> LatestReleaseLookup:
            fetched = await self.pypi.fetch_latest(target.name)
            if isinstance(fetched, LatestRelease):
                self._pypi_latest_cache.set(name, fetched)
            return fetched

        return await self._pypi_latest_flights.run(name, fetch_and_store)

    async def _add_publish_times(
        self,
        relation: ResolvedRelation,
        declaring_side: _Collected,
        declared_side: _Collected,
        deadline: float,
    ) -> tuple[_Collected, _Collected]:
        """Give each found npm side without a date its publication instant, if it can be read.

        The lookup is optional: the verdict was already settled except for release order,
        so a packument that cannot be read - too large, a failure, the budget spent - leaves
        that order unavailable and is reported as a non-required row, never as
        ``lookup_failed``. It runs inside what is left of the call's budget, not a new one.
        """
        sides: tuple[tuple[_Collected, Target, LookupRole], ...] = (
            (declaring_side, relation.declaring, "declaring"),
            (declared_side, relation.declared_about, "declared_about"),
        )
        tasks: list[asyncio.Task[_Collected]] = []
        try:
            async with asyncio.timeout_at(deadline):
                async with asyncio.TaskGroup() as group:
                    tasks = [
                        group.create_task(self._with_publish_time(side, target, role))
                        for side, target, role in sides
                    ]
        except TimeoutError:
            pass
        # The tasks are created before the block first yields, so even a deadline that
        # has already passed finds one task per side here, cancelled.
        settled = [
            task.result()
            if task.done() and not task.cancelled()
            else _publish_time_failed(side, target, role, "timeout")
            for task, (side, target, role) in zip(tasks, sides, strict=True)
        ]
        return settled[0], settled[1]

    async def _with_core_metadata(
        self, side: _Collected, target: Target, role: LookupRole, deadline: float
    ) -> _Collected:
        """``side`` with the dependency list its wheel's core metadata records.

        The lookup is optional: it only replaces "no list recorded" with a list, so a file
        that cannot be read - a failure, a digest that does not match, the budget spent -
        leaves the side as it was and adds a non-required row, never ``lookup_failed``.
        """
        document = side.document
        if (
            not isinstance(target, PyPITarget)
            or not self.pypi.reads_core_metadata
            or document is None
            or document.core_metadata is None
        ):
            return side
        lookup: CoreMetadataLookup
        try:
            async with asyncio.timeout_at(deadline):
                lookup = await self._core_metadata(document.core_metadata)
        except TimeoutError:
            lookup = CoreMetadataFailed(detail="timeout")
        match lookup:
            case CoreMetadata():
                return replace(
                    side,
                    document=with_core_metadata(document, lookup),
                    checks=(
                        *side.checks,
                        SourceCheck(
                            source=self.pypi.core_metadata_source_id,
                            target=target,
                            role=role,
                            outcome="ok",
                            required=False,
                        ),
                    ),
                )
            case CoreMetadataFailed(detail=detail):
                return replace(
                    side,
                    checks=(
                        *side.checks,
                        SourceCheck(
                            source=self.pypi.core_metadata_source_id,
                            target=target,
                            role=role,
                            outcome="failed",
                            required=False,
                            detail=detail,
                        ),
                    ),
                )
            case _:
                assert_never(lookup)

    async def _core_metadata(self, ref: CoreMetadataRef) -> CoreMetadataLookup:
        cached = self._core_metadata_cache.get(ref.url)
        if cached is not None:
            return cached

        async def fetch_and_store() -> CoreMetadataLookup:
            fetched = await self.pypi.fetch_core_metadata(ref)
            if isinstance(fetched, CoreMetadata):
                self._core_metadata_cache.set(ref.url, fetched)
            return fetched

        return await self._core_metadata_flights.run(ref.url, fetch_and_store)

    async def _publish_times(self, target: NpmTarget) -> PublishTimesLookup:
        name = str(target.name)
        cached = self._publish_time_cache.get(name)
        if cached is not None:
            return cached

        async def fetch_and_store() -> PublishTimesLookup:
            fetched = await self.npm.fetch_publish_times(target.name)
            if isinstance(fetched, PublishTimes):
                self._publish_time_cache.set(name, fetched)
            return fetched

        return await self._publish_time_flights.run(name, fetch_and_store)

    async def _with_publish_time(
        self, side: _Collected, target: Target, role: LookupRole
    ) -> _Collected:
        if not _wants_publish_time(side, target) or not isinstance(target, NpmTarget):
            return side
        version = str(target.version)
        was_cached = self._publish_time_cache.get(str(target.name)) is not None
        lookup = await self._publish_times(target)
        if (
            was_cached
            and isinstance(lookup, PublishTimes)
            and lookup.at(version) is None
            and self._may_recheck(f"npm-time:{target.name}")
        ):
            # A packument cached before this version was published cannot date it.
            self._publish_time_cache.discard(str(target.name))
            lookup = await self._publish_times(target)
        match lookup:
            case PublishTimesFailed(detail=detail):
                return _publish_time_failed(side, target, role, detail)
            case PublishTimes():
                times = lookup
            case _:
                assert_never(lookup)
        released_at = times.at(version)
        if released_at is None:
            # The packument was read but holds no instant for this version; nothing
            # orders it, and saying so is a narrower coverage, not a missing release.
            return _publish_time_failed(side, target, role, "version_missing")
        return replace(
            side,
            released_at=released_at,
            checks=(
                *side.checks,
                SourceCheck(
                    source=self.npm.publish_time_source_id,
                    target=target,
                    role=role,
                    outcome="ok",
                    required=False,
                ),
            ),
        )

    # ----------------------------------------------------------------------------------
    # get_compatibility_context
    # ----------------------------------------------------------------------------------

    async def get_compatibility_context(
        self, target: Target
    ) -> GetCompatibilityContextResult:
        """Return comparison material for one release. This tool never judges.

        A runtime target reaches this with nothing to declare - the release indexes carry
        no version constraints - so the material it contributes is the pair of facts its
        publisher does state, assembled by :func:`_lifecycle_of`. That is why the support
        schedule is fetched here as well as on the verdict path.
        """
        deadline = asyncio.get_running_loop().time() + self.request_budget_seconds
        side = await self._collect_one_with_budget(
            target, role="declaring", with_lifecycle=True
        )
        side = await self._with_core_metadata(side, target, "declaring", deadline)
        state_notices = release_state_notices("subject", side.yanked, side.deprecated)
        if not side.found and not any(
            check.required and check.outcome == "failed" for check in side.checks
        ):
            # Same pointer as the verdict path: say whether the version or the name is
            # the thing to correct.
            pointer_checks, notice = await self._missing_release_pointer(
                target, role="declaring", argument="subject", deadline=deadline
            )
            if pointer_checks:
                side = replace(side, checks=(*side.checks, *pointer_checks))
            if notice is not None:
                state_notices.append(notice)
        checks = side.checks

        evidence: list[Evidence] = []
        constraints: list[ContextConstraint] = []
        marker_guarded = False
        extra_guarded = False

        if side.document is not None:
            evidence.extend(side.document.evidence)
            for claim in side.document.claims:
                constraint, guards = _claim_to_constraint(claim)
                marker_guarded = marker_guarded or guards[0]
                extra_guarded = extra_guarded or guards[1]
                if constraint is not None:
                    constraints.append(constraint)
            constraints, bundled_evidence = _mark_bundled(
                constraints, side.document.bundled
            )
            evidence.extend(bundled_evidence)
            wheel_notice, wheel_evidence = _wheel_coverage_notice(target, side.document)
            if wheel_notice is not None:
                state_notices.append(wheel_notice)
                evidence.extend(wheel_evidence)
            platform = side.document.platform
            if platform is not None:
                # npm refuses the release on any other platform (EBADPLATFORM), which no
                # version constraint shows, so it travels as a notice with its field.
                state_notices.append(
                    Notice(
                        code="platform_restricted",
                        evidence_ids=(platform.evidence.id,),
                        detail=platform.render(),
                    )
                )
                evidence.append(platform.evidence)

        outcome = build_context(
            ContextInput(
                target=target,
                release_found=side.found,
                constraints=tuple(constraints),
                lifecycle=_lifecycle_of(target, side),
                evidence=tuple(evidence),
                lookups=checks,
                marker_guarded=marker_guarded,
                extra_guarded=extra_guarded,
                notices=tuple(state_notices),
                dependencies_recorded=(
                    side.document is None or side.document.dependencies_recorded
                ),
            )
        )
        return build_context_result(
            target=target,
            outcome=outcome,
            summary=summarise_context(
                target=target,
                outcome=outcome,
                sources=checks,
                declares_nothing=(
                    side.document is not None and side.document.declares_nothing
                ),
            ),
            evidence=evidence,
            sources=checks,
        )

    # ----------------------------------------------------------------------------------
    # Collection
    # ----------------------------------------------------------------------------------

    async def _collect_both(
        self, declaring: Target, declared_about: Target
    ) -> tuple[_Collected, _Collected]:
        """Fetch both sides concurrently under one scope.

        ``TaskGroup`` binds the children's lifetime to this call: if one raises, its sibling
        is cancelled, cleanup is awaited, and the error leaves this scope - it cannot be
        left running past the response.
        """
        declaring_task: asyncio.Task[_Collected] | None = None
        declared_task: asyncio.Task[_Collected] | None = None
        declaring_progress = _RuntimeProgress()
        declared_progress = _RuntimeProgress()
        try:
            async with asyncio.timeout(self.request_budget_seconds):
                async with asyncio.TaskGroup() as group:
                    declaring_task = group.create_task(
                        self._collect_one(
                            declaring,
                            role="declaring",
                            with_lifecycle=False,
                            progress=declaring_progress,
                        )
                    )
                    declared_task = group.create_task(
                        self._collect_one(
                            declared_about,
                            role="declared_about",
                            with_lifecycle=True,
                            progress=declared_progress,
                        )
                    )
        except TimeoutError:
            return (
                self._completed_or_timeout(
                    declaring_task, declaring, "declaring", declaring_progress
                ),
                self._completed_or_timeout(
                    declared_task, declared_about, "declared_about", declared_progress
                ),
            )
        if declaring_task is None or declared_task is None:  # pragma: no cover
            raise InvariantViolation("collection tasks were not created")
        return declaring_task.result(), declared_task.result()

    async def _collect_one_with_budget(
        self, target: Target, *, role: LookupRole, with_lifecycle: bool
    ) -> _Collected:
        """Collect one target without letting it outlive the request budget."""
        progress = _RuntimeProgress()
        try:
            async with asyncio.timeout(self.request_budget_seconds):
                return await self._collect_one(
                    target,
                    role=role,
                    with_lifecycle=with_lifecycle,
                    progress=progress,
                )
        except TimeoutError:
            return self._timed_out(target, role, progress)

    def _completed_or_timeout(
        self,
        task: asyncio.Task[_Collected] | None,
        target: Target,
        role: LookupRole,
        progress: _RuntimeProgress,
    ) -> _Collected:
        if task is not None and task.done() and not task.cancelled():
            return task.result()
        return self._timed_out(target, role, progress)

    def _timed_out(
        self, target: Target, role: LookupRole, progress: _RuntimeProgress
    ) -> _Collected:
        """Represent an exhausted call-level budget as a lookup failure.

        A recorded index in ``progress`` settles which lookup the budget actually stopped:
        the required document had answered and only the optional schedule was outstanding.
        That is an optional failure, and it is reported as exactly the answer the server
        would have given had the schedule failed for any other reason - the release fact
        the index established, plus a non-required ``timeout`` row and the
        ``EolUnavailable`` that stops step 5 from calling an open-ended gate ``supported``.
        Reporting a required failure there would throw away a confirmed release date, or a
        confirmed *missing* release, that had already been read from an official source.

        With no recorded index, only the required source is reported. Which document was
        still in flight is not knowable here, and the optional one is not what decided the
        outcome: one failed required lookup already means ``lookup_failed``, and naming a
        second source the server cannot prove it opened would put an invented row in
        ``sources_checked``.
        """
        match target:
            case PyPITarget() | NpmTarget():
                source = self._adapter_for(target).source_id
            case PythonRuntimeTarget() | NodeRuntimeTarget():
                if progress.index is not None:
                    return _runtime_collected(
                        target,
                        index=progress.index,
                        lifecycle=RuntimeSourceFailed(detail="timeout"),
                        role=role,
                    )
                source = index_source_id(target)
            case _:
                assert_never(target)
        return _Collected(
            document=None,
            released_at=None,
            eol=EolUnavailable(detail="timeout"),
            yanked=None,
            found=False,
            checks=(
                SourceCheck(
                    source=source,
                    target=target,
                    role=role,
                    outcome="failed",
                    required=True,
                    detail="timeout",
                ),
            ),
        )

    async def _collect_one(
        self,
        target: Target,
        *,
        role: LookupRole,
        with_lifecycle: bool,
        progress: _RuntimeProgress,
    ) -> _Collected:
        match target:
            case PythonRuntimeTarget() | NodeRuntimeTarget():
                return await self._collect_runtime(
                    target,
                    role=role,
                    with_lifecycle=with_lifecycle,
                    progress=progress,
                )
            case PyPITarget() | NpmTarget():
                # A registry release is one document and one required lookup, so there is
                # no partial answer a timeout could discard.
                return await self._collect_registry(target, role=role)
            case _:
                assert_never(target)

    async def _collect_runtime(
        self,
        target: Target,
        *,
        role: LookupRole,
        with_lifecycle: bool,
        progress: _RuntimeProgress,
    ) -> _Collected:
        """Read a runtime release from its official index, and its line's end of life.

        The support schedule is consulted only where the response will rest on it, so that
        ``sources_checked`` never names a document nothing was read from. There are exactly
        two such places, and the caller says which one this is rather than the role being
        read as a proxy for it: the side a declaration is *about*, whose open-ended gate
        the end-of-life fact bounds, and ``get_compatibility_context``, which reports the
        date as a fact about the release itself. The context tool passes ``declaring`` for
        its single target, so ``role`` could not have told the two apart.
        """
        if with_lifecycle:
            # Structured: both documents are fetched under one scope, and a failure in one
            # cancels the other rather than leaving it running past the response.
            #
            # The required index is awaited in the group's own body while only the optional
            # schedule runs as a child task, so the split between them is in the shape of
            # the code rather than in a comment about it. It is also what makes the index
            # recoverable: `progress` is written the instant the index answers, which is
            # before the group begins waiting on the schedule, so a budget that expires
            # during that wait no longer takes the index down with it.
            async with asyncio.TaskGroup() as group:
                lifecycle_task = group.create_task(self._runtime_lifecycle(target))
                index = await self._runtime_index(target)
                progress.index = index
            lifecycle: RuntimeLifecycleLookup | None = lifecycle_task.result()
        else:
            # Nothing to record: with no sibling to wait for, this returns as soon as the
            # index answers, and a `progress` written here could only invent a schedule row
            # for a document this call never opened.
            index = await self._runtime_index(target)
            lifecycle = None

        return _runtime_collected(target, index=index, lifecycle=lifecycle, role=role)

    async def _runtime_index(self, target: Target) -> RuntimeIndexLookup:
        source = index_source_id(target)
        was_cached = self._index_cache.get(source) is not None
        index = await self._cached_document(
            self._index_cache,
            self._index_flights,
            source,
            lambda: self.runtimes.fetch_index(target),
        )
        if (
            was_cached
            and isinstance(select_release(index, target), RuntimeReleaseAbsent)
            and self._may_recheck(f"runtime:{source}")
        ):
            # The cached index may predate the release; absence is only stated from a
            # copy fresh enough to have listed it.
            self._index_cache.discard(source)
            index = await self._cached_document(
                self._index_cache,
                self._index_flights,
                source,
                lambda: self.runtimes.fetch_index(target),
            )
        return index

    async def _runtime_lifecycle(self, target: Target) -> RuntimeLifecycleLookup:
        return await self._cached_document(
            self._lifecycle_cache,
            self._lifecycle_flights,
            lifecycle_source_id(target),
            lambda: self.runtimes.fetch_lifecycle(target),
        )

    @staticmethod
    async def _cached_document[T](
        cache: TtlCache[SourceId, T],
        flights: SingleFlight[SourceId, T],
        key: SourceId,
        fetch: Callable[[], Awaitable[T]],
    ) -> T:
        """Return the cached official document for ``key``, fetching it when absent.

        Only successes are cached. A runtime document is keyed by source rather than by
        release, so caching a failure would replay one bad minute to *every* runtime
        question for the whole TTL - unlike a registry entry, whose key confines a cached
        failure to the one release that failed.

        ``fetch`` is a factory rather than an awaitable so that a cache hit costs nothing:
        the request is never even constructed. A miss joins any fetch of the same document
        already in flight, so a cold cache costs one request however many callers arrive.
        """
        cached = cache.get(key)
        if cached is not None:
            return cached

        async def fetch_and_store() -> T:
            document = await fetch()
            if not isinstance(document, RuntimeSourceFailed):
                cache.set(key, document)
            return document

        return await flights.run(key, fetch_and_store)

    async def _collect_registry(
        self, target: Target, *, role: LookupRole
    ) -> _Collected:
        adapter = self._adapter_for(target)
        key: ReleaseCacheKey = (
            adapter.source_id,
            namespace_of(target),
            str(name_of(target)),
            str(version_of(target)),
        )

        async def fetch_and_store() -> ReleaseLookup:
            fetched = await adapter.fetch_release(target)
            if isinstance(fetched, ReleaseNotFound):
                # Absence is an answer, but one that a publish can overturn any minute.
                self._cache.set(key, fetched, ttl_seconds=self._absence_ttl())
            elif not isinstance(fetched, LookupFailed):
                # A document and a 404 are answers the registry gave about this exact
                # release. A failure is not: it is a fact about one attempt - a timeout, a
                # 503, a rate limit - and caching it would replay that attempt as
                # `lookup_failed` to every caller asking about the same release for the
                # whole TTL, on a server whose whole promise is to consult the source at
                # request time.
                self._cache.set(key, fetched)
            return fetched

        cached = self._cache.get(key)
        lookup = (
            cached
            if cached is not None
            # Concurrent requests for the same release share one fetch.
            else await self._release_flights.run(key, fetch_and_store)
        )

        match lookup:
            case ReleaseDocument():
                return _Collected(
                    document=lookup,
                    released_at=lookup.released_at,
                    eol=EolNotApplicable(),
                    yanked=lookup.yanked,
                    deprecated=lookup.deprecated,
                    found=True,
                    checks=(
                        SourceCheck(
                            source=adapter.source_id,
                            target=target,
                            role=role,
                            outcome="ok",
                        ),
                    ),
                )
            case ReleaseNotFound():
                return _Collected(
                    document=None,
                    released_at=None,
                    eol=EolNotApplicable(),
                    yanked=None,
                    found=False,
                    checks=(
                        SourceCheck(
                            source=adapter.source_id,
                            target=target,
                            role=role,
                            outcome="not_found",
                        ),
                    ),
                )
            case LookupFailed(detail=detail):
                return _Collected(
                    document=None,
                    released_at=None,
                    eol=EolNotApplicable(),
                    yanked=None,
                    found=False,
                    checks=(
                        SourceCheck(
                            source=adapter.source_id,
                            target=target,
                            role=role,
                            outcome="failed",
                            # Both sides are required. The declaring side carries the
                            # declaration; the counterpart carries the premise that the
                            # exact release asked about exists at all, and step 5 reads
                            # its publication date. Marking the counterpart optional -
                            # as this once did - let a failed lookup fall through to
                            # `release_not_found`, which asserts as fact that the release
                            # does not exist when the server never got an answer.
                            required=True,
                            detail=detail,
                        ),
                    ),
                )
            case _:
                assert_never(lookup)

    def _adapter_for(self, target: Target) -> PyPIAdapter | NpmAdapter:
        match target:
            case PyPITarget():
                return self.pypi
            case NpmTarget():
                return self.npm
            case _:
                # Runtime targets never reach a registry adapter; the caller dispatches first.
                raise TypeError(f"no registry adapter for {target!r}")

    # ----------------------------------------------------------------------------------
    # Helpers
    # ----------------------------------------------------------------------------------

    async def aclose(self) -> None:
        """Release the shared HTTP client, when this service owns one.

        The adapters are stateless views over a fetcher, so lifetime belongs to whoever
        created the fetcher. `cli.build_service` passes it in; a test wiring a fake fetcher
        passes nothing and this is a no-op.
        """
        if self.fetcher is not None:
            await self.fetcher.aclose()


def _selected_claims(
    relation: ResolvedRelation, declaring_side: _Collected
) -> tuple[Claim, ...]:
    if declaring_side.document is None:
        return ()
    return select_claims(declaring_side.document, TargetId.of(relation.declared_about))


def _note_runtime_lookalike(verdict: Verdict, relation: ResolvedRelation) -> Verdict:
    """Point at the runtime namespace when an open answer names a package called like one.

    Only an ``Unknown`` gets it: a decided verdict means the package itself was the
    subject of a real declaration, and the caller asked about the package it meant.
    """
    if not isinstance(verdict, Unknown) or not any(
        shares_runtime_name(t) for t in (relation.declaring, relation.declared_about)
    ):
        return verdict
    return replace(
        verdict,
        notices=sorted_notices(
            (*verdict.notices, Notice(code="runtime_named_as_package"))
        ),
    )


def _note_same_package(verdict: Verdict, relation: ResolvedRelation) -> Verdict:
    """Say so when both arguments name one package.

    ``requests 2.32.3`` against ``requests 2.31.0`` asks what a release declares about an
    older copy of itself, which no registry records, so the answer stays open. The caller
    most likely wanted to know whether upgrading breaks anything, which is out of scope;
    the notice says that instead of leaving a bare ``no_declared_relationship``. Only an
    ``Unknown`` gets it, since a self-reference that was evaluated already answers.
    """
    declaring, declared_about = relation.declaring, relation.declared_about
    if (
        not isinstance(verdict, Unknown)
        or not isinstance(declaring, PyPITarget | NpmTarget)
        or type(declaring) is not type(declared_about)
        or declaring.name != name_of(declared_about)
    ):
        return verdict
    return replace(
        verdict,
        notices=sorted_notices((*verdict.notices, Notice(code="same_package"))),
    )


def _wheels_evidence(
    document: ReleaseDocument, target: PyPITarget, substantiates: str
) -> NarrativeEvidence | None:
    """Evidence about a PyPI release's file list, citing the fetch that read it."""
    if document.files_retrieved_at is None:
        return None
    return NarrativeEvidence(
        id="pypi:wheels",
        tier="A",
        source_type="registry_metadata",
        title=f"Distribution metadata for {target.name} {target.version}",
        url=project_page_url(target),
        substantiates=substantiates,
        provenance=Fetched(retrieved_at=document.files_retrieved_at),
    )


def _wheel_coverage_notice(
    target: Target, document: ReleaseDocument
) -> tuple[Notice | None, tuple[Evidence, ...]]:
    """Name the CPython versions a PyPI release's live wheels are built for.

    ``requires_python`` says where a release may be installed; the wheels say where pip
    can install it without a compiler. numpy 1.26.4 declares ``>=3.9`` and ships wheels for
    3.9-3.12 only. The list goes in the notice's ``detail``; whether a source distribution
    backs the other versions picks the code. Yanked wheels are left out: pip skips them
    while any live file fits. A pure (``py3-none``) or wheel-less release gets nothing.
    """
    if not isinstance(target, PyPITarget):
        return None, ()
    coverage = cpython_coverage(document.wheel_tags)
    if coverage is None:
        return None, ()
    # A yanked sdist still builds an exact pin wherever no live file fits, as
    # `_note_wheel_coverage` counts it, so it backs the other versions too.
    builds_from_source = document.has_sdist or document.has_yanked_sdist
    fallback = (
        "other CPython versions build it from the source distribution."
        if builds_from_source
        else "no source distribution is published for other CPython versions."
    )
    evidence = _wheels_evidence(
        document,
        target,
        f"The wheels {target.name} {target.version} publishes are built for CPython "
        f"{coverage.render()}; {fallback}",
    )
    if evidence is None:
        return None, ()
    code: NoticeCode = (
        "wheels_built_for_cpython"
        if builds_from_source
        else "wheels_built_for_cpython_only"
    )
    return Notice(code=code, evidence_ids=(evidence.id,), detail=coverage.render()), (
        evidence,
    )


def _note_wheel_coverage(
    verdict: Verdict, relation: ResolvedRelation, declaring_side: _Collected
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when no published wheel can be installed on the runtime being asked about.

    ``requires_python`` admitting CPython 3.13 is the release's declaration; whether pip
    can install it there without a compiler depends on the wheels it actually ships.
    numpy 1.26.4 declares ``>=3.9`` and publishes none for 3.13. The verdict stays about
    the declaration, so only a notice is added, with the file listing as its evidence, and
    only to an answer that weighed the declaration: an exclusion makes the wheels moot, and
    a missing or unreadable release leaves nothing to add them to. A
    release that ships no wheel at all (a pure source release) is left alone: building
    from source is then its only path on every version, not a gap at this one.

    Yanked files follow pip's rule for an exact pin: they are skipped while any file that
    fits the interpreter is not yanked, and used when every such file is. So a live source
    distribution outranks a yanked wheel, and a yanked wheel that fits is still installable
    when nothing live fits.
    """
    document = declaring_side.document
    runtime = relation.declared_about
    if (
        not (
            isinstance(verdict, Supported)
            or (
                isinstance(verdict, Unknown)
                and verdict.reason == "insufficient_evidence"
            )
        )
        or document is None
        or not (document.wheel_tags or document.yanked_wheel_tags)
        or not isinstance(relation.declaring, PyPITarget)
        or not isinstance(runtime, PythonRuntimeTarget)
    ):
        return verdict, ()
    release = versions.release_tuple(runtime.version)
    if len(release) < 2:
        return verdict, ()
    major, minor = release[0], release[1]
    if fits_cpython(document.wheel_tags, major, minor):
        return verdict, ()
    if not document.has_sdist and fits_cpython(
        document.yanked_wheel_tags, major, minor
    ):
        return verdict, ()
    builds_from_source = document.has_sdist or document.has_yanked_sdist
    declaring = relation.declaring
    fallback = (
        "pip would have to build it from the source distribution."
        if builds_from_source
        else "no source distribution is published either, so pip has nothing to install."
    )
    evidence = _wheels_evidence(
        document,
        declaring,
        f"None of the wheels {declaring.name} {declaring.version} publishes is built "
        f"for CPython {major}.{minor}; {fallback}",
    )
    if evidence is None or any(item.id == evidence.id for item in document.evidence):
        return verdict, ()
    code: NoticeCode = (
        "no_wheel_for_runtime" if builds_from_source else "no_distribution_for_runtime"
    )
    notice = Notice(code=code, evidence_ids=(evidence.id,))
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice))), (
        evidence,
    )


def _note_aliased_copy(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
    *,
    taken: set[EvidenceId],
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the subject also installs the counterpart under another name.

    @isaacs/cliui 8.0.2 requires ``string-width`` ``^5.1.2`` and also declares
    ``"string-width-cjs": "npm:string-width@^4.2.0"``. Asked about string-width 4.2.3, the
    gate on the name ``string-width`` decides, so the verdict stays ``unsupported``; the
    aliased copy lives in its own folder and the package reaches it only by the alias. It is
    reported with its evidence so the caller sees why 4.x still ends up installed, and is
    never evaluated: no import of ``string-width`` resolves to it.

    ``taken`` holds the ids of evidence other notices already brought in. The counterpart's
    own declarations use the same id scheme, so an alias named like one of them is left
    out rather than allowed to overwrite the other notice's source.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NpmTarget)
    ):
        return verdict, ()
    taken = taken | {item.id for item in document.evidence}
    evidence = tuple(
        alias.evidence
        for alias in document.aliases
        if alias.package == relation.declared_about.name
        and alias.evidence.id not in taken
    )
    if not evidence:
        return verdict, ()
    notice = Notice(
        code="counterpart_installed_under_alias",
        evidence_ids=tuple(item.id for item in evidence),
    )
    return (
        replace(verdict, notices=sorted_notices((*verdict.notices, notice))),
        evidence,
    )


def _note_bundled_copy(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the subject ships its own copy of the counterpart.

    npm 10.9.0 bundles ``semver``, so installing npm never resolves its ``^7.6.3`` range
    against the registry: the copy packed at publish time is what runs. The range is still
    the publisher's own statement and the verdict stands on it; the notice tells the caller
    that another semver release would not be the one npm uses.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NpmTarget)
    ):
        return verdict, ()
    evidence = tuple(
        item.evidence
        for item in document.bundled
        if item.package == relation.declared_about.name
    )
    if not evidence:
        return verdict, ()
    notice = Notice(
        code="counterpart_bundled", evidence_ids=tuple(item.id for item in evidence)
    )
    return (
        replace(verdict, notices=sorted_notices((*verdict.notices, notice))),
        evidence,
    )


def _note_platform_restriction(
    verdict: Verdict, declared_side: _Collected
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the release the verdict is about installs on some platforms only.

    esbuild 0.24.0 requires ``@esbuild/linux-x64`` at ``0.24.0`` as an optional
    dependency, and the verdict says the version fits. It does not say that npm installs
    that package on Linux x64 alone, refusing it elsewhere or skipping it when optional,
    which the package's own ``os`` and ``cpu`` fields state. The verdict stands.
    """
    document = declared_side.document
    if document is None or document.platform is None:
        return verdict, ()
    platform = document.platform
    notice = Notice(
        code="counterpart_platform_restricted",
        evidence_ids=(platform.evidence.id,),
        detail=platform.render(),
    )
    return (
        replace(verdict, notices=sorted_notices((*verdict.notices, notice))),
        (platform.evidence,),
    )


def _note_prerelease_exclusion(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> Verdict:
    """Say so when npm's pre-release rule is the only thing that rejects the counterpart.

    ``>=1.0.0`` rejects ``2.0.0-beta.1``: npm matches a pre-release only against a range
    naming a pre-release of the same ``[major, minor, patch]``. The verdict stays
    ``unsupported``, because that is what npm does, but without the notice the answer
    reads as if the version number itself were out of range. The notice is added only
    when every range the verdict cites would admit the release once pre-releases are
    included; a range that rejects the number as well needs no such explanation.
    """
    document = declaring_side.document
    if document is None or not isinstance(verdict, Unsupported):
        return verdict
    by_id = {item.id: item for item in document.evidence}
    cited = [by_id.get(identifier) for identifier in verdict.verdict_evidence_ids]
    version = relation.declared_about.version
    if not all(
        isinstance(item, VersionConstraintEvidence)
        and versions.excluded_only_as_prerelease(item.expression, item.scheme, version)
        for item in cited
    ):
        return verdict
    notice = Notice(
        code="counterpart_prerelease_excluded",
        evidence_ids=verdict.verdict_evidence_ids,
    )
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


_NODE_RUNTIME: Final = TargetId(namespace="runtime", name=CanonicalName("node"))


def _note_engines_node_mismatch(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> Verdict:
    """Say what npm does when the Node.js release falls outside ``engines.node``.

    ``engines.node`` is a support statement, so a Node.js outside it is not proven
    incompatible and the answer stays open: eslint 9.17.0 states
    ``^18.18.0 || ^20.9.0 || >=21.1.0`` and Node.js 18.17.0 is ``unknown``. npm still acts
    on the range, though: it warns with EBADENGINE, and refuses under engine-strict. That
    is an installer fact, not a compatibility verdict, so it is a notice on the statements
    that leave the release out, matched with npm's own ``satisfies``.

    npm's engine check (npm-install-checks ``checkEngine``) passes ``includePrerelease``,
    unlike the dependency ranges ``versions.admits`` models, so it accepts
    ``22.0.0-rc.1`` under ``>=18``. A pre-release Node.js is left without the notice
    rather than judged by the wrong rule.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NodeRuntimeTarget)
    ):
        return verdict
    version = relation.declared_about.version
    if "-" in version.raw:
        return verdict
    outside = tuple(
        claim.evidence_id
        for claim in document.claims
        if isinstance(claim, CompatibilityStatement)
        and claim.declared_about == _NODE_RUNTIME
        and versions.admits(claim.expression, claim.scheme, version) is False
    )
    if not outside:
        return verdict
    notice = Notice(code="engines_node_mismatch", evidence_ids=outside)
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


def _note_engines_node_undeclared(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> Verdict:
    """Say what npm does when the release declares no ``engines.node`` at all.

    vue 3.5.13 has no ``engines`` field, so nothing relates it to any Node.js and the
    answer is ``evidence_not_found``. That alone reads as "nothing could be read", when
    the manifest was read and simply states no range: npm runs no Node.js version check
    for such a release (``engines.npm`` is checked on its own and is not this), and the
    publisher has said nothing about where it runs. The
    notice carries no evidence id, because the point is the absence of a declaration.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(verdict, Unknown)
        or verdict.reason != "evidence_not_found"
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NodeRuntimeTarget)
        or any(
            isinstance(claim, CompatibilityStatement | InstallationGate)
            and claim.declared_about == _NODE_RUNTIME
            for claim in document.claims
        )
    ):
        return verdict
    notice = Notice(code="engines_node_undeclared")
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


def _statement_explanation(statement: CompatibilityStatement) -> str:
    """Say what a publisher's support statement is and what the installer does with it."""
    if statement.declared_about == _NODE_RUNTIME:
        return (
            "Declared in engines.node by the release metadata: npm warns on a Node.js "
            "outside the range but still installs unless engine-strict is set."
        )
    return (
        "Declared as a supported range."
        if statement.stance == "supports"
        else "Declared as an excluded range."
    )


# Notices that already say which copy of the counterpart npm installs for the subject.
_COPY_NOTICES: Final = frozenset(
    {"counterpart_bundled", "counterpart_installed_under_alias"}
)


def _note_nested_copy(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> Verdict:
    """Say so when npm can still install the counterpart beside a private copy.

    express 4.21.0 lists ``debug`` 2.6.9 in ``dependencies``, so debug 4.3.4 is outside
    its range and the verdict is ``unsupported``. But npm resolves such a range for express
    alone: a project on debug 4.3.4 keeps it, and npm nests debug 2.6.9 under express. Only
    a peer is shared with the project, so a peer conflict is the one npm refuses. The
    verdict stays on the declared range; the notice tells the caller that the exclusion
    means "not the copy express uses", not "cannot be installed together". It is added
    only when every range the verdict cites is a ranged, non-peer npm dependency, and not
    when the counterpart is bundled or installed under an alias, which
    ``counterpart_bundled`` and ``counterpart_installed_under_alias`` already explain.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NpmTarget)
        or any(notice.code in _COPY_NOTICES for notice in verdict.notices)
    ):
        return verdict
    gates = {
        claim.evidence_id: claim
        for claim in document.claims
        if isinstance(claim, InstallationGate)
    }
    cited = [gates.get(identifier) for identifier in verdict.verdict_evidence_ids]
    if not cited or not all(
        gate is not None and not gate.peer and not gate.not_a_range for gate in cited
    ):
        return verdict
    notice = Notice(
        code="counterpart_nested_copy", evidence_ids=verdict.verdict_evidence_ids
    )
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


def _note_peer_conflict(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> Verdict:
    """Say so when the exclusion is a peer conflict npm refuses to install.

    next 15.0.3 lists ``react`` in ``peerDependencies`` as ``^18.2.0 || 19.0.0-rc-…``, so
    react 19.0.0 is ``unsupported``. Unlike a regular dependency, a peer is the project's
    own copy, so npm cannot nest a second one: npm 7 and later stop the install with
    ERESOLVE unless ``--legacy-peer-deps`` or ``--force`` is set. That holds for an
    optional peer too, because npm checks an optional peer that is present. It is the
    counterpart of ``counterpart_nested_copy`` and added only when every range the verdict
    cites is a ranged npm peer, and not when the counterpart is bundled or installed
    under an alias, which the notices in ``_COPY_NOTICES`` already explain.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NpmTarget)
        or any(notice.code in _COPY_NOTICES for notice in verdict.notices)
    ):
        return verdict
    gates = {
        claim.evidence_id: claim
        for claim in document.claims
        if isinstance(claim, InstallationGate)
    }
    cited = [gates.get(identifier) for identifier in verdict.verdict_evidence_ids]
    if not cited or not all(
        gate is not None and gate.peer and not gate.not_a_range for gate in cited
    ):
        return verdict
    notice = Notice(
        code="counterpart_peer_conflict", evidence_ids=verdict.verdict_evidence_ids
    )
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


def _note_resolution_conflict(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> Verdict:
    """Say so when a Requires-Dist exclusion means pip and uv cannot resolve the pair.

    tensorflow 2.18.0 requires ``numpy<2.1.0,>=1.26.0``, so numpy 2.1.0 is ``unsupported``.
    A Python environment holds one copy of each distribution, so unlike npm there is no
    nested copy to fall back on: pip's resolver (20.3 and later) stops with
    ResolutionImpossible and uv finds no solution when both are pinned. The note is the
    PyPI counterpart of ``counterpart_peer_conflict`` and is added only when every range
    the verdict cites is a Requires-Dist gate of the subject.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, PyPITarget)
        or not isinstance(relation.declared_about, PyPITarget)
    ):
        return verdict
    gates = {
        claim.evidence_id
        for claim in document.claims
        if isinstance(claim, InstallationGate) and not claim.not_a_range
    }
    cited = verdict.verdict_evidence_ids
    if not cited or not all(identifier in gates for identifier in cited):
        return verdict
    notice = Notice(code="counterpart_resolution_conflict", evidence_ids=cited)
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


def _note_pip_skip(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> Verdict:
    """Say what pip does with a release whose Requires-Python excludes the runtime.

    numpy 1.26.4 declares ``Requires-Python: >=3.9,<3.13``, so CPython 3.13.0 is
    ``unsupported``. pip enforces that field before it looks at any file: a pinned
    install finds no matching distribution, and an unpinned one picks the newest release
    whose Requires-Python admits the interpreter *and* that has a file pip can install
    there; a wheel-only release built for other CPythons is skipped as well. Both are what a caller asking
    "can I use this release" next needs to know. Added only when every range the verdict
    cites is the subject's own Requires-Python gate.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, PyPITarget)
        or not isinstance(relation.declared_about, PythonRuntimeTarget)
    ):
        return verdict
    gates = {
        claim.evidence_id
        for claim in document.claims
        if isinstance(claim, InstallationGate)
    }
    cited = verdict.verdict_evidence_ids
    if not cited or not all(identifier in gates for identifier in cited):
        return verdict
    notice = Notice(code="pip_skips_release", evidence_ids=cited)
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


def _note_unranged_optional_peer(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the subject names the counterpart only as a rangeless optional peer.

    typescript-eslint 8.15.0 against typescript stays ``no_declared_relationship``: the name sits
    in ``peerDependenciesMeta`` alone, which npm never turns into a version check. Only that
    answer gets the notice; any other verdict already rests on a real declaration.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(verdict, Unknown)
        or verdict.reason != "no_declared_relationship"
        or not isinstance(relation.declared_about, NpmTarget)
    ):
        return verdict, ()
    evidence = tuple(
        peer.evidence
        for peer in document.unranged_optional_peers
        if peer.package == relation.declared_about.name
    )
    if not evidence:
        return verdict, ()
    notice = Notice(
        code="counterpart_optional_peer_without_range",
        evidence_ids=tuple(item.id for item in evidence),
    )
    return (
        replace(verdict, notices=sorted_notices((*verdict.notices, notice))),
        evidence,
    )


def _note_dev_dependency(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the subject names the counterpart in ``devDependencies``.

    A library that builds with typescript lists it there and nowhere else, so asking it
    about typescript stays ``no_declared_relationship``: npm installs development
    dependencies only for the package's own checkout, never for a project that depends on
    it. The notice carries the range as written, which tells the caller what the publisher
    developed against without passing it off as a requirement. Only that answer gets it;
    any other verdict already rests on a real declaration.
    """
    document = declaring_side.document
    if (
        document is None
        or not isinstance(verdict, Unknown)
        or verdict.reason != "no_declared_relationship"
        or not isinstance(relation.declared_about, NpmTarget)
    ):
        return verdict, ()
    entry = next(
        (
            item
            for item in document.dev_dependencies
            if item.package == relation.declared_about.name
        ),
        None,
    )
    if entry is None:
        return verdict, ()
    notice = Notice(
        code="counterpart_dev_dependency",
        evidence_ids=(entry.evidence.id,),
        detail=entry.expression,
    )
    return (
        replace(verdict, notices=sorted_notices((*verdict.notices, notice))),
        (entry.evidence,),
    )


def _looks_for_reverse_declaration(verdict: Verdict) -> bool:
    return isinstance(verdict, Unknown) and verdict.reason in (
        "no_declared_relationship",
        "evidence_not_found",
    )


def _note_reverse_declaration(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring_side: _Collected,
    declared_side: _Collected,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the counterpart declares the edge the subject does not.

    A dependency rule is directional: ``react -> react-dom`` asks what react declares, and
    react declares nothing about react-dom, so the answer stays ``no_declared_relationship``.
    But react-dom's own manifest, already read to confirm the release exists, names react
    as a peer - the declaration the caller most likely meant to ask about. It is reported
    as a notice with that evidence and never evaluated here: reading it would answer the
    other question, which the caller has to ask by swapping the arguments. The same holds
    when the subject's dependency list was never recorded (numpy 2.1.0 on PyPI): nothing
    was seen on its side, and pandas's requirement on numpy is still the other question.
    """
    if not _looks_for_reverse_declaration(verdict):
        return verdict, ()
    document = declared_side.document
    if document is None:
        return verdict, ()
    claims = [
        claim
        for claim in select_claims(document, TargetId.of(relation.declaring))
        if isinstance(claim, InstallationGate)
    ]
    if not claims:
        return verdict, ()
    wanted = {claim.evidence_id for claim in claims}
    taken = (
        {item.id for item in declaring_side.document.evidence}
        if declaring_side.document is not None
        else set()
    )
    evidence = tuple(item for item in document.evidence if item.id in wanted)
    # An id the declaring document already uses would make two catalogue entries share
    # it; the notice is a pointer, so it is left out rather than allowed to blur them.
    if not evidence or any(item.id in taken for item in evidence):
        return verdict, ()
    notice = Notice(
        code="counterpart_declares_subject",
        evidence_ids=tuple(item.id for item in evidence),
    )
    return (
        replace(verdict, notices=sorted_notices((*verdict.notices, notice))),
        evidence,
    )


def _has_open_upper_bound(verdict: Verdict) -> bool:
    return isinstance(verdict, Unknown) and any(
        cause_kind(cause) == "open_upper_bound" for cause in verdict.causes
    )


def _waits_on_release_order(verdict: Verdict) -> bool:
    """Is this verdict open only for want of a publication date?"""
    return isinstance(verdict, Unknown) and any(
        cause_kind(cause) == "release_order_unavailable" for cause in verdict.causes
    )


def _wants_publish_time(side: _Collected, target: Target) -> bool:
    return isinstance(target, NpmTarget) and side.found and side.released_at is None


def _publish_time_failed(
    side: _Collected, target: Target, role: LookupRole, detail: str
) -> _Collected:
    if not _wants_publish_time(side, target):
        return side
    return replace(
        side,
        checks=(
            *side.checks,
            SourceCheck(
                source="npm_publish_time",
                target=target,
                role=role,
                outcome="failed",
                required=False,
                detail=detail,
            ),
        ),
    )


def _runtime_collected(
    target: Target,
    *,
    index: RuntimeIndexLookup,
    lifecycle: RuntimeLifecycleLookup | None,
    role: LookupRole,
) -> _Collected:
    """Turn a runtime's fetched documents into one side's contribution. Pure and total.

    Both the completed path and the budget-expiry path assemble their answer here, so a
    row in ``sources_checked`` cannot describe a different lookup from the one the verdict
    was computed from, whichever path produced it.

    ``lifecycle`` is ``None`` only where no schedule lookup was made at all, which
    :func:`~dependency_compat_mcp.adapters.runtimes.select_eol` reports as
    ``EolNotApplicable`` - distinct from a schedule that was asked for and could not be
    read, which must remain able to block a decided verdict.
    """
    release = select_release(index, target)
    checks = [index_check(target, release, role=role)]
    if lifecycle is not None:
        checks.append(lifecycle_check(target, lifecycle, role=role))

    match release:
        case RuntimeReleaseFound(released_at=released_at):
            released, found = released_at, True
        case RuntimeReleaseAbsent() | RuntimeReleaseUnavailable():
            released, found = None, False
        case _:
            assert_never(release)

    return _Collected(
        document=None,
        released_at=released,
        eol=select_eol(lifecycle, target),
        yanked=None,
        found=found,
        checks=tuple(checks),
        eol_as_of=(
            lifecycle.retrieved_at if isinstance(lifecycle, RuntimeLifecycle) else None
        ),
    )


def _runtime_eol(eol: EolStatus) -> RuntimeEol:
    """Narrow a collected status to the three cases a runtime release can be in.

    ``EolNotApplicable`` means "this target has no support lifecycle", which is true of a
    registry package and of nothing else. Reaching it here would mean the caller built a
    lifecycle for a package, so it raises for the same reason
    :func:`~dependency_compat_mcp.adapters.runtimes.runtime_of` does: a defect surfaces as
    a tool error rather than being smuggled into a response as a fourth status.
    """
    match eol:
        case EolPublished() | EolUnpublished() | EolUnavailable():
            return eol
        case EolNotApplicable():
            raise InvariantViolation(
                "a registry release has no support lifecycle to report"
            )
        case _:
            assert_never(eol)


def _lifecycle_of(target: Target, side: _Collected) -> ReleaseLifecycle | None:
    """The lifecycle block ``get_compatibility_context`` reports, if the target has one.

    ``None`` in the two cases where there is nothing to state rather than something
    unknown: a registry release, which has no support lifecycle at all, and a runtime
    release the index does not list or could not be read for - both of which
    :func:`~dependency_compat_mcp.domain.context.build_context` already answers as
    ``release_not_found`` or ``lookup_failed``, from the same lookups.
    """
    match target:
        case PyPITarget() | NpmTarget():
            return None
        case PythonRuntimeTarget() | NodeRuntimeTarget():
            if not side.found:
                return None
            if (
                side.released_at is None
            ):  # pragma: no cover - a found release has a date
                raise InvariantViolation(
                    "a runtime release found in the official index must carry its date"
                )
            return ReleaseLifecycle(
                released_at=side.released_at,
                eol=_runtime_eol(side.eol),
                as_of=side.eol_as_of,
            )
        case _:
            assert_never(target)


def _mark_bundled(
    constraints: list[ContextConstraint], bundled: tuple[BundledDependency, ...]
) -> tuple[list[ContextConstraint], tuple[Evidence, ...]]:
    """Point out the requirements the release satisfies with a copy in its own tarball.

    npm 10.9.0 requires ``semver ^7.6.3`` and also bundles semver, so installing npm
    unpacks the bundled copy and never resolves that range against the registry. The
    range is still the publisher's statement and stays as given; the explanation and the
    ``bundleDependencies`` evidence tell a caller comparing a semver release against it
    that npm will not be the one to install that release.
    """
    by_name = {item.package: item.evidence for item in bundled}
    if not by_name:
        return constraints, ()
    marked: list[ContextConstraint] = []
    cited: dict[EvidenceId, Evidence] = {}
    for constraint in constraints:
        copy = by_name.get(constraint.counterpart.name)
        if (
            copy is None
            or constraint.relation != "requires"
            or constraint.counterpart.namespace != "npm"
        ):
            marked.append(constraint)
            continue
        cited[copy.id] = copy
        marked.append(
            replace(
                constraint,
                explanation=constraint.explanation
                + " The release also ships its own copy in its tarball "
                "(bundleDependencies), so npm installs that copy rather than "
                "resolving this range against the registry.",
                evidence_ids=(*constraint.evidence_ids, copy.id),
            )
        )
    return marked, tuple(cited.values())


def _claim_to_constraint(
    claim: Claim,
) -> tuple[ContextConstraint | None, tuple[bool, bool]]:
    """Project one claim onto a context constraint.

    Returns the constraint plus ``(marker_guarded, extra_guarded)``, because 03 wants those
    two facts recorded as limitations even when the guarded claim still produces material.
    """
    match claim:
        case InstallationGate(condition=condition):
            marker_guarded = (
                condition is not None
                and condition.decidability == "environment_dependent"
            )
            extra_guarded = (
                condition is not None and condition.decidability == "extra_guarded"
            )
            if claim.not_a_range:
                explanation = (
                    "Declared by the release metadata through a URL, path, repository "
                    "or tag rather than a version range, so it admits or excludes no "
                    "registry release."
                )
            elif claim.optional_peer:
                explanation = (
                    "Declared as an optional peer by the release metadata: npm does "
                    "not install it, but an installed copy must satisfy this range."
                )
            elif claim.optional_dependency:
                explanation = (
                    "Declared as an optional dependency by the release metadata: npm "
                    "skips it where it cannot be installed, but a copy it installs "
                    "satisfies this range."
                )
            elif claim.peer:
                explanation = (
                    "Declared as a peer by the release metadata: the package uses the "
                    "copy installed beside it, which must satisfy this range."
                )
            elif claim.declared_about.namespace == "npm":
                explanation = (
                    "Declared as a dependency by the release metadata: npm installs a "
                    "copy within this range for this package, nested under it when the "
                    "project uses a release outside the range."
                )
            elif claim.declared_about.namespace == "runtime":
                explanation = (
                    "Declared as Requires-Python by the release metadata: pip does not "
                    "install this release on a Python outside the range."
                )
            else:
                explanation = (
                    "Declared as Requires-Dist by the release metadata: pip installs "
                    "one copy for the whole environment, which must satisfy this range."
                )
            if condition is not None:
                explanation += f" Conditional on: {condition.expression}"
            return (
                ContextConstraint(
                    relation="requires",
                    counterpart=claim.declared_about,
                    version_expression=claim.expression,
                    version_scheme=claim.scheme,
                    condition=condition,
                    explanation=explanation,
                    evidence_ids=(claim.evidence_id,),
                    optional=claim.optional_peer or claim.optional_dependency,
                ),
                (marker_guarded, extra_guarded),
            )
        case CompatibilityStatement(stance=stance):
            return (
                ContextConstraint(
                    relation="supports" if stance == "supports" else "excludes",
                    counterpart=claim.declared_about,
                    version_expression=claim.expression,
                    version_scheme=claim.scheme,
                    # A support statement carries no PEP 508 marker: `engines.node` is a
                    # bare range, not one guarded by an environment.
                    condition=None,
                    explanation=_statement_explanation(claim),
                    evidence_ids=(claim.evidence_id,),
                ),
                (False, False),
            )
        case Corroboration():
            # A tier-C enumeration is not a constraint: it carries no range, and 03 forbids
            # it from standing on its own. It stays out of `constraints` by construction.
            return None, (False, False)
        case _:
            assert_never(claim)
