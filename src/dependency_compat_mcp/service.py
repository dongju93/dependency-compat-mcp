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
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final, Literal, assert_never

from packaging.version import Version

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
    IndexFiles,
    IndexFilesFailed,
    IndexFilesLookup,
    LatestRelease,
    LatestReleaseFailed,
    LatestReleaseLookup,
    LookupFailed,
    ProjectStatus,
    ProjectStatusFailed,
    ProjectStatusLookup,
    ReleaseDocument,
    ReleaseLookup,
    ReleaseNotFound,
    select_claims,
)
from dependency_compat_mcp.adapters.pypi import (
    PyPIAdapter,
    agreed_requirements,
    with_core_metadata,
)
from dependency_compat_mcp.adapters.runtimes import (
    RuntimeIndex,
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
from dependency_compat_mcp.domain import versions, wheels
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
    InstallationGate,
    LookupOutcome,
    LookupRole,
    ReleaseFacts,
    SourceCheck,
    SourceId,
    YankedInfo,
    claim_evidence_id,
    official_day,
    settle_marker,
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
from dependency_compat_mcp.domain.node_builds import NodeBuilds
from dependency_compat_mcp.domain.relations import (
    ResolvedRelation,
    UnsupportedRelation,
    resolve_relation,
)
from dependency_compat_mcp.domain.summaries import summarise_context, summarise_verdict
from dependency_compat_mcp.domain.targets import (
    ExactVersion,
    NodeRuntimeTarget,
    NpmTarget,
    Pep440Version,
    PyPITarget,
    PythonRuntimeTarget,
    SemverVersion,
    Target,
    TargetId,
    name_of,
    namespace_of,
    parse_npm_name,
    version_of,
)
from dependency_compat_mcp.infra.cache import TtlCache
from dependency_compat_mcp.infra.http import DEFAULT_REQUEST_BUDGET, HttpxJsonFetcher
from dependency_compat_mcp.infra.singleflight import SingleFlight
from dependency_compat_mcp.notes import (
    NODE_RUNTIME,
    annotate,
    environment_wheel_notice,
    extras_notice,
    looks_for_reverse_declaration,
    platform_environment_notice,
    project_status_notice,
    requires_python_notice,
    wheel_coverage_notice,
)

__all__ = ["DEFAULT_CACHE_TTL_SECONDS", "CompatibilityService"]

logger = logging.getLogger(__name__)

DEFAULT_CACHE_TTL_SECONDS: Final = 900.0

# One registry document per exact release; one runtime document per official source. The
# runtime documents answer every version, so they are keyed by source alone - a per-version
# key would re-fetch the same 300 KB index for each release asked about.
type ReleaseCacheKey = tuple[SourceId, str, str, str]
# One side's PEP 792 status (``None`` when unread or not a PyPI target) and its row.
type _StatusRead = tuple[ProjectStatus | None, SourceCheck | None]
# Two release indexes and two support schedules; nothing else can enter these caches.
_RUNTIME_CACHE_ENTRIES: Final = 2
# Release documents read to find a `newest_admitted` candidate that is not withdrawn.
_POINTER_CHECKS: Final = 3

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
    # The official builds a Node.js release index lists for this release, if any.
    builds: NodeBuilds | None = None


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
    # PyPI's PEP 792 project status, keyed by project name.
    _project_status_cache: TtlCache[str, ProjectStatus] = field(init=False, repr=False)
    _project_status_flights: SingleFlight[str, ProjectStatusLookup] = field(
        init=False, repr=False
    )
    # PyPI's simple-index file lists, keyed by project name; read only when asked for.
    _index_files_cache: TtlCache[str, IndexFiles] = field(init=False, repr=False)
    _index_files_flights: SingleFlight[str, IndexFilesLookup] = field(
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
        self._project_status_cache = TtlCache(
            ttl_seconds=self.cache_ttl_seconds, clock=self.clock
        )
        self._project_status_flights = SingleFlight()
        self._index_files_cache = TtlCache(
            ttl_seconds=self.cache_ttl_seconds, clock=self.clock
        )
        self._index_files_flights = SingleFlight()
        self._rechecked = TtlCache(ttl_seconds=self._absence_ttl(), clock=self.clock)

    def _absence_ttl(self) -> float:
        return min(ABSENCE_RECHECK_SECONDS, self.cache_ttl_seconds)

    def _may_recheck(self, document_key: str) -> bool:
        """Claim this window's one re-read of a document that lacked a release."""
        if self._rechecked.get(document_key) is not None:
            return False
        self._rechecked.set(document_key, True)
        return True

    async def _project_status(
        self, target: Target, role: LookupRole, deadline: float
    ) -> _StatusRead:
        """PyPI's PEP 792 status for ``target``'s project, and the row saying what was read.

        Optional, like the latest pointer: it runs inside the call's budget, and a failure
        only leaves the status out. Any other target has no such status, and no row.
        """
        if not isinstance(target, PyPITarget):
            return None, None
        name = str(target.name)
        lookup: ProjectStatusLookup | None = self._project_status_cache.get(name)
        if lookup is None:

            async def fetch_and_store() -> ProjectStatusLookup:
                fetched = await self.pypi.fetch_project_status(target.name)
                if isinstance(fetched, ProjectStatus):
                    self._project_status_cache.set(name, fetched)
                return fetched

            try:
                async with asyncio.timeout_at(deadline):
                    lookup = await self._project_status_flights.run(
                        name, fetch_and_store
                    )
            except TimeoutError:
                lookup = ProjectStatusFailed(detail="timeout")
        # A 404 index page is PyPI's answer that no such project is served, not a source
        # that could not be read, so it is recorded as such and limits nothing.
        absent = (
            isinstance(lookup, ProjectStatusFailed) and lookup.detail == "not_found"
        )
        check = SourceCheck(
            source=self.pypi.project_status_source_id,
            target=_release_of(target),
            role=role,
            outcome=(
                "ok"
                if isinstance(lookup, ProjectStatus)
                else "not_found"
                if absent
                else "failed"
            ),
            required=False,
            detail=(
                lookup.detail
                if isinstance(lookup, ProjectStatusFailed) and not absent
                else None
            ),
        )
        return (lookup if isinstance(lookup, ProjectStatus) else None), check

    async def _project_statuses(
        self, relation: ResolvedRelation, deadline: float
    ) -> tuple[_StatusRead, _StatusRead]:
        """Both sides' project statuses, read concurrently."""
        declaring, declared = await asyncio.gather(
            self._project_status(relation.declaring, "declaring", deadline),
            self._project_status(relation.declared_about, "declared_about", deadline),
        )
        return declaring, declared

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
        # The project status never feeds a decision, so it runs beside every other
        # lookup and is joined only at the end: a stalled index page must not spend the
        # budget that the dependency metadata or the release order still need.
        statuses = asyncio.create_task(self._project_statuses(relation, deadline))
        try:
            return await self._check_with_statuses(relation, deadline, statuses)
        finally:
            statuses.cancel()

    async def _check_with_statuses(
        self,
        relation: ResolvedRelation,
        deadline: float,
        statuses: asyncio.Task[tuple[_StatusRead, _StatusRead]],
    ) -> CheckCompatibilityResult:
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
        missing: tuple[Notice, ...] = ()
        if isinstance(verdict, Unknown) and verdict.reason == "release_not_found":
            # The caller's next move is to correct an argument, and the summary alone
            # cannot say whether the version or the whole package name is wrong.
            declaring_side, declared_side, missing = await self._look_up_missing(
                relation, declaring_side, declared_side, deadline
            )
            verdict = self._evaluate(relation, declaring_side, declared_side)
        if looks_for_reverse_declaration(verdict):
            # The counterpart's list is where a reverse declaration is looked for, so it
            # is worth completing only when the subject's own list settled nothing.
            declared_side = await self._with_core_metadata(
                declared_side, relation.declared_about, "declared_about", deadline
            )
            # Re-derived so a failed optional row is reported as a coverage limitation,
            # as for the latest-release pointer; the decision itself cannot move.
            verdict = self._evaluate(relation, declaring_side, declared_side)
        (
            (declaring_status, declaring_row),
            (declared_status, declared_row),
        ) = await statuses
        if declaring_row is not None or declared_row is not None:
            if declaring_row is not None:
                declaring_side = replace(
                    declaring_side, checks=(*declaring_side.checks, declaring_row)
                )
            if declared_row is not None:
                declared_side = replace(
                    declared_side, checks=(*declared_side.checks, declared_row)
                )
            # Re-derived so a failed status row is reported as a coverage limitation;
            # the decision itself cannot move.
            verdict = self._evaluate(relation, declaring_side, declared_side)
        checks_before = (declaring_side.checks, declared_side.checks)
        admitted, declaring_side, declared_side = await self._newest_admitted(
            relation, verdict, declaring_side, declared_side, declared_status, deadline
        )
        picked, declaring_side = await self._pip_pick(
            relation, verdict, declaring_side, deadline
        )
        if (declaring_side.checks, declared_side.checks) != checks_before:
            # Re-derived so a failed packument row is reported as a coverage limitation;
            # the decision itself cannot move.
            verdict = self._evaluate(relation, declaring_side, declared_side)
        verdict = replace(
            verdict,
            notices=sorted_notices((*verdict.notices, *missing, *admitted, *picked)),
        )
        verdict, note_evidence = annotate(
            verdict,
            relation,
            declaring_side.document,
            declared_side.document,
            runtime_builds=declared_side.builds,
        )
        status_evidence: list[Evidence] = []
        # Notice codes follow the caller's argument order, as for yanks.
        declaring_is_subject = relation.declaring == relation.subject
        for target, status, side in (
            (
                relation.declaring,
                declaring_status,
                "subject" if declaring_is_subject else "counterpart",
            ),
            (
                relation.declared_about,
                declared_status,
                "counterpart" if declaring_is_subject else "subject",
            ),
        ):
            noted = project_status_notice(target, status, side)
            if noted is not None:
                notice, evidence = noted
                verdict = replace(
                    verdict, notices=sorted_notices((*verdict.notices, notice))
                )
                status_evidence.append(evidence)
        note_evidence = (*note_evidence, *status_evidence)
        end_of_life = _end_of_life_notice(verdict, declared_side)
        if end_of_life is not None:
            verdict = replace(
                verdict, notices=sorted_notices((*verdict.notices, end_of_life))
            )
        return self._check_result(
            relation,
            declaring_side,
            declared_side,
            verdict,
            latest,
            no_newer,
            note_evidence,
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
        for (role, _, side), (checks, pointed) in zip(missing, pointers, strict=True):
            if checks:
                updated[role] = replace(side, checks=(*side.checks, *checks))
            notices.extend(pointed)
        return updated["declaring"], updated["declared_about"], tuple(notices)

    async def _missing_release_pointer(
        self,
        target: Target,
        *,
        role: LookupRole,
        argument: Literal["subject", "counterpart"],
        deadline: float,
    ) -> tuple[tuple[SourceCheck, ...], tuple[Notice, ...]]:
        """Read the registry's latest release for a package whose release was not found.

        A 404 there means the registry has no package by that name at all; an answer means
        the package exists and only the version is wrong, and names the release to try.
        Optional like every other pointer: it runs inside what is left of the call's
        budget, a failure only leaves the notice out, and the answer stays
        ``release_not_found`` either way.

        npm names are case-sensitive and every name registered since 2017 is lowercase,
        so ``React`` is a different, unregistered name from ``react``. When an npm name
        with capitals is unknown, the lowercase spelling is looked up the same way and,
        if the registry has it, named in the notice's ``detail``.

        When the package exists, the newest final release in the requested version's
        line (``5.1.x``, else ``5.x``) is named too, unless it is the latest release
        already named: a caller who mistyped a patch number wants the release beside it,
        not the next major. It comes from the version list the registry already serves
        for this package - the npm packument's ``time`` map, PyPI's simple-index page -
        and is left out whenever that list cannot be read. A runtime is pointed at the
        same two releases from its official release index (:meth:`_runtime_pointer`).
        """
        if not isinstance(target, PyPITarget | NpmTarget):
            return (), self._runtime_pointer(target, argument)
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
                    return (check,), ()
                code: NoticeCode = (
                    "subject_version_not_found"
                    if argument == "subject"
                    else "counterpart_version_not_found"
                )
                notices = [Notice(code=code, detail=version)]
                line = await self._newest_in_line(target, deadline)
                if line is not None and line != version:
                    notices.append(
                        Notice(
                            code=(
                                "subject_newest_in_line"
                                if argument == "subject"
                                else "counterpart_newest_in_line"
                            ),
                            detail=line,
                        )
                    )
                return (check,), tuple(notices)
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
                    (Notice(code=code, detail=spelling),),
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
                ), ()
            case _:
                assert_never(lookup)

    def _runtime_pointer(
        self, target: Target, argument: Literal["subject", "counterpart"]
    ) -> tuple[Notice, ...]:
        """The runtime releases to try instead of one its official index does not list.

        The index that said the release is missing is the one read here, from the cache
        the lookup just filled, so its row already stands in ``sources_checked`` and no
        second request goes out: going through :meth:`_runtime_index` would read a cached
        absence as a reason to fetch the index again. It has no ``latest`` tag, so its
        newest final release is named, then the newest in the requested version's own
        line when that is a different release.
        """
        index = self._index_cache.get(index_source_id(target))
        if not isinstance(index, RuntimeIndex):
            return ()
        version = version_of(target)
        newest = versions.newest_release(index.released_at, version)
        if newest is None:
            return ()
        notices = [
            Notice(
                code=(
                    "subject_version_not_found"
                    if argument == "subject"
                    else "counterpart_version_not_found"
                ),
                detail=newest,
            )
        ]
        line = versions.newest_in_line(index.released_at, version)
        if line is not None and line[1] != newest:
            notices.append(
                Notice(
                    code=(
                        "subject_newest_in_line"
                        if argument == "subject"
                        else "counterpart_newest_in_line"
                    ),
                    detail=line[1],
                )
            )
        return tuple(notices)

    async def _newest_admitted(
        self,
        relation: ResolvedRelation,
        verdict: Verdict,
        declaring_side: _Collected,
        declared_side: _Collected,
        declared_status: ProjectStatus | None,
        deadline: float,
    ) -> tuple[tuple[Notice, ...], _Collected, _Collected]:
        """Name the newest release of the rejected side this server would call supported.

        An ``unsupported`` answer leaves the caller asking which release to use instead,
        and the ranges that decide it are already read. A candidate has to satisfy every
        range the declaring release puts on that package or runtime - not only the ones
        the rejected version broke - and a range that cannot be compared names nothing.
        An open range covers only a release out by the time the declaring release was
        published; on a runtime it covers none, because the lifecycle rule the decision
        also applies there is not one a release list can settle. The release list is one
        this call reads anyway - the PyPI index page behind the project status, the cached
        runtime index - except on npm, where the packuments are read now and recorded as
        optional rows. On PyPI an open range also has the index's file list read, as an
        optional row, because only the files' upload times date its versions.
        """
        if not isinstance(verdict, Unsupported):
            return (), declaring_side, declared_side
        gates = tuple(
            claim
            for claim in _selected_claims(relation, declaring_side)
            if isinstance(claim, InstallationGate)
            and (
                claim.condition is None
                or claim.condition.decidability != "always_false"
            )
        )
        if not gates or any(gate.not_a_range for gate in gates):
            return (), declaring_side, declared_side
        ranges = tuple((gate.expression, gate.scheme) for gate in gates)
        open_range = any(not gate.bounded_above for gate in gates)
        target = relation.declared_about
        published: Iterable[str] | Mapping[str, datetime]
        published_by = declaring_side.released_at
        released_at: Mapping[str, datetime] | None = None
        match target:
            case PyPITarget():
                published = (
                    declared_status.versions or ()
                    if declared_status is not None
                    else ()
                )
                if open_range and published_by is not None and published:
                    # The index's version list carries no dates; its file list does.
                    files, declared_side = await self._recorded_index_files(
                        declared_side, target, "declared_about", deadline
                    )
                    released_at = (
                        wheels.earliest_uploads(files.files)
                        if files is not None
                        else None
                    )
            case NpmTarget():
                times, declared_side = await self._recorded_publish_times(
                    declared_side, target, "declared_about", deadline
                )
                published = times.by_version if times is not None else ()
                declaring = relation.declaring
                if (
                    open_range
                    and published_by is None
                    and isinstance(declaring, NpmTarget)
                ):
                    # The adapter dates no npm release; the packument does.
                    own, declaring_side = await self._recorded_publish_times(
                        declaring_side, declaring, "declaring", deadline
                    )
                    published_by = (
                        own.at(str(declaring.version)) if own is not None else None
                    )
            case PythonRuntimeTarget() | NodeRuntimeTarget():
                index = self._index_cache.get(index_source_id(target))
                published = index.released_at if isinstance(index, RuntimeIndex) else ()
                published_by = None
            case _:
                assert_never(target)
        newest, declared_side = await self._installable_pointer(
            versions.admitted_releases(
                published,
                target.version,
                ranges,
                published_by=published_by,
                released_at=released_at,
            ),
            target,
            declared_side,
            deadline,
        )
        if newest is None:
            return (), declaring_side, declared_side
        notice = Notice(
            code="newest_admitted",
            detail=newest,
            evidence_ids=tuple(dict.fromkeys(gate.evidence_id for gate in gates)),
        )
        return (notice,), declaring_side, declared_side

    async def _installable_pointer(
        self,
        admitted: Iterable[tuple[str, ExactVersion]],
        target: Target,
        side: _Collected,
        deadline: float,
    ) -> tuple[str | None, _Collected]:
        """The newest of ``admitted``, preferring one its registry has not withdrawn.

        pip passes over a yanked release unless it is pinned, and npm's own pick passes
        over a deprecated one while another satisfies the range, so the pointer does the
        same. Each registry candidate's release document is read - from the release cache
        when another call already has it - and recorded as an optional row; a withdrawn
        one gives way to the next, at most :data:`_POINTER_CHECKS` times. When none of
        those is clean, or a document cannot be read, the newest candidate is named as
        before: the server would still call it supported, with its yank or deprecation as
        a notice. A runtime release has no such state, so its first candidate stands.
        """
        newest: str | None = None
        for checked, (spelled, exact) in enumerate(admitted):
            if newest is None:
                newest = spelled
            if not isinstance(target, PyPITarget | NpmTarget):
                return spelled, side
            if checked == _POINTER_CHECKS:
                break
            candidate: PyPITarget | NpmTarget
            match target, exact:
                case PyPITarget(), Pep440Version():
                    candidate = PyPITarget(name=target.name, version=exact)
                case NpmTarget(), SemverVersion():
                    candidate = NpmTarget(name=target.name, version=exact)
                case _:
                    break
            try:
                async with asyncio.timeout_at(deadline):
                    read = await self._collect_registry(
                        candidate, role="declared_about"
                    )
            except TimeoutError:
                read = None
            row = (
                replace(read.checks[0], required=False)
                if read is not None
                else SourceCheck(
                    source=self._adapter_for(candidate).source_id,
                    target=candidate,
                    role="declared_about",
                    outcome="failed",
                    required=False,
                    detail="timeout",
                )
            )
            side = replace(side, checks=(*side.checks, row))
            if read is None or not read.found:
                break
            if read.yanked is None and read.deprecated is None:
                return spelled, side
        return newest, side

    async def _recorded_publish_times(
        self,
        side: _Collected,
        target: NpmTarget,
        role: LookupRole,
        deadline: float,
    ) -> tuple[PublishTimes | None, _Collected]:
        """The packument's time map for ``target``, with its row added once to ``side``."""
        try:
            async with asyncio.timeout_at(deadline):
                times = await self._publish_times(target)
        except TimeoutError:
            times = PublishTimesFailed(detail="timeout")
        read = isinstance(times, PublishTimes)
        if not any(
            check.source == self.npm.publish_time_source_id and check.target == target
            for check in side.checks
        ):
            side = replace(
                side,
                checks=(
                    *side.checks,
                    SourceCheck(
                        source=self.npm.publish_time_source_id,
                        target=target,
                        role=role,
                        outcome="ok" if read else "failed",
                        required=False,
                        detail=None
                        if isinstance(times, PublishTimes)
                        else times.detail,
                    ),
                ),
            )
        return (times if isinstance(times, PublishTimes) else None), side

    async def _recorded_index_files(
        self, side: _Collected, target: PyPITarget, role: LookupRole, deadline: float
    ) -> tuple[IndexFiles | None, _Collected]:
        """PyPI's file list for ``target``'s project, with its row added once to ``side``.

        Read only when an answer needs what no other document holds - upload dates for
        an open range, or the files pip would choose from - because the list grows with
        every upload.
        """
        name = str(target.name)
        files: IndexFilesLookup | None = self._index_files_cache.get(name)
        if files is None:

            async def fetch_and_store() -> IndexFilesLookup:
                fetched = await self.pypi.fetch_index_files(target.name)
                if isinstance(fetched, IndexFiles):
                    self._index_files_cache.set(name, fetched)
                return fetched

            try:
                async with asyncio.timeout_at(deadline):
                    files = await self._index_files_flights.run(name, fetch_and_store)
            except TimeoutError:
                files = IndexFilesFailed(detail="timeout")
        release = _release_of(target)
        if not any(
            check.source == self.pypi.index_files_source_id and check.target == release
            for check in side.checks
        ):
            side = replace(
                side,
                checks=(
                    *side.checks,
                    SourceCheck(
                        source=self.pypi.index_files_source_id,
                        target=release,
                        role=role,
                        outcome="ok" if isinstance(files, IndexFiles) else "failed",
                        required=False,
                        detail=None if isinstance(files, IndexFiles) else files.detail,
                    ),
                ),
            )
        return (files if isinstance(files, IndexFiles) else None), side

    async def _pip_pick(
        self,
        relation: ResolvedRelation,
        verdict: Verdict,
        side: _Collected,
        deadline: float,
    ) -> tuple[tuple[Notice, ...], _Collected]:
        """Name the release an unpinned ``pip install`` would take on the rejected Python.

        When a release's Requires-Python excludes the runtime, the summary already says
        pip falls back to another release. Which one is a fact of the index now: the
        newest final release with an unyanked file whose ``requires-python`` admits the
        interpreter and that installs there, on the platform the caller stated if any.
        The file list is read for it, as an optional row on the declaring side.
        """
        declaring, runtime = relation.declaring, relation.declared_about
        if not (
            isinstance(verdict, Unsupported)
            and isinstance(declaring, PyPITarget)
            and isinstance(runtime, PythonRuntimeTarget)
        ):
            return (), side
        files, side = await self._recorded_index_files(
            side, declaring, "declaring", deadline
        )
        if files is None:
            return (), side
        environment = dict(declaring.environment or ())
        picked = wheels.pip_pick(
            files.files,
            runtime.version.parsed,
            wheels.stated_platform(environment) if environment else None,
        )
        if picked is None or Version(picked) == declaring.version.parsed:
            return (), side
        return (Notice(code="pip_picks_release", detail=picked),), side

    async def _newest_in_line(
        self, target: PyPITarget | NpmTarget, deadline: float
    ) -> str | None:
        """The newest final release in ``target``'s release line, read without a new row.

        Both lists are ones this call reads anyway and caches - the packument behind the
        npm latest pointer, the index page behind the PyPI project status - so the row
        each already adds says what was read; this only looks at the versions it lists.
        """
        if isinstance(target, NpmTarget):
            try:
                async with asyncio.timeout_at(deadline):
                    times = await self._publish_times(target)
            except TimeoutError:
                return None
            published: Iterable[str] = (
                times.by_version if isinstance(times, PublishTimes) else ()
            )
        else:
            status, _ = await self._project_status(target, "declaring", deadline)
            published = status.versions or () if status is not None else ()
        line = versions.newest_in_line(published, target.version)
        return None if line is None else line[1]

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
        """``side`` with the dependency list its wheels' core metadata records.

        One metadata file is read per operating system and Python major version the
        release's wheels cover, because metadata may differ between wheels and one wheel's
        list is not the release's. A package every file declares alike is the release's
        requirement; one the files declare differently is left out, and the list then stays
        unrecorded (row detail ``wheels_disagree``), so its absence rules nothing out. The
        lookup is optional: a file that cannot be read - a failure, a digest that does not
        match, the budget spent - leaves the side as it was and adds a non-required row,
        never ``lookup_failed``.
        """
        document = side.document
        if (
            not isinstance(target, PyPITarget)
            or not self.pypi.reads_core_metadata
            or document is None
            or not document.core_metadata
        ):
            return side
        lookups: list[CoreMetadataLookup]
        try:
            async with asyncio.timeout_at(deadline):
                lookups = list(
                    await asyncio.gather(
                        *(self._core_metadata(ref) for ref in document.core_metadata)
                    )
                )
        except TimeoutError:
            lookups = [CoreMetadataFailed(detail="timeout")]

        def row(outcome: LookupOutcome, detail: str | None = None) -> SourceCheck:
            return SourceCheck(
                source=self.pypi.core_metadata_source_id,
                target=target,
                role=role,
                outcome=outcome,
                required=False,
                detail=detail,
            )

        read: list[CoreMetadata] = []
        for lookup in lookups:
            match lookup:
                case CoreMetadata():
                    read.append(lookup)
                case CoreMetadataFailed(detail=detail):
                    return replace(side, checks=(*side.checks, row("failed", detail)))
                case _:
                    assert_never(lookup)
        # Wheels that record different requirements for a package leave that package's
        # declaration unsettled; the rest is still the whole release's.
        agreed, complete = agreed_requirements(read)
        return replace(
            side,
            document=_with_install(
                with_core_metadata(document, agreed, complete=complete), target
            ),
            checks=(
                *side.checks,
                row("ok", None if complete else "wheels_disagree"),
            ),
        )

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
        # As on the verdict path, the status runs beside the other lookups and is joined
        # last, so it never spends the budget the dependency metadata needs.
        status_lookup = asyncio.create_task(
            self._project_status(target, "declaring", deadline)
        )
        try:
            return await self._context_with_status(target, deadline, status_lookup)
        finally:
            status_lookup.cancel()

    async def _context_with_status(
        self,
        target: Target,
        deadline: float,
        status_lookup: asyncio.Task[_StatusRead],
    ) -> GetCompatibilityContextResult:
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
            pointer_checks, pointed = await self._missing_release_pointer(
                target, role="declaring", argument="subject", deadline=deadline
            )
            if pointer_checks:
                side = replace(side, checks=(*side.checks, *pointer_checks))
            state_notices.extend(pointed)
        status, status_row = await status_lookup
        if status_row is not None:
            side = replace(side, checks=(*side.checks, status_row))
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
            wheel_notice, wheel_evidence = wheel_coverage_notice(target, side.document)
            if wheel_notice is not None:
                state_notices.append(wheel_notice)
                evidence.extend(wheel_evidence)
            python_notice = requires_python_notice(target, side.document)
            if python_notice is not None:
                state_notices.append(python_notice)
            extra_notice, extra_evidence = extras_notice(target, side.document)
            if extra_notice is not None:
                state_notices.append(extra_notice)
                evidence.extend(extra_evidence)
            environment_notice, environment_evidence = environment_wheel_notice(
                target, side.document
            )
            if environment_notice is not None:
                state_notices.append(environment_notice)
                evidence.extend(environment_evidence)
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
                refused = platform_environment_notice(target, side.document)
                if refused is not None:
                    state_notices.append(refused)

        if status is not None:
            # The status describes the whole project, so it stands even when this
            # release could not be read: a quarantine is worth saying either way.
            status_noted = project_status_notice(target, status, "subject")
            if status_noted is not None:
                state_notices.append(status_noted[0])
                evidence.append(status_noted[1])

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
        self, requested: Target, *, role: LookupRole
    ) -> _Collected:
        # The registry document is about the release, whatever extras the install selects,
        # so it is fetched, cached and cited under the bare release; the selection is
        # applied to its claims afterwards.
        target = _release_of(requested)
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
                    document=_with_install(lookup, requested),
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


def _statement_explanation(statement: CompatibilityStatement) -> str:
    """Say what a publisher's support statement is and what the installer does with it."""
    if statement.declared_about == NODE_RUNTIME:
        return (
            "Declared in engines.node by the release metadata: npm warns on a Node.js "
            "outside the range but still installs unless engine-strict is set."
        )
    return (
        "Declared as a supported range."
        if statement.stance == "supports"
        else "Declared as an excluded range."
    )


def _release_of(target: Target) -> Target:
    """The release a registry document is about: the target without its install choices."""
    if isinstance(target, PyPITarget) and (
        target.extras is not None or target.environment is not None
    ):
        return replace(target, extras=None, environment=None)
    return target


def _with_install(document: ReleaseDocument, target: Target) -> ReleaseDocument:
    """``document`` with its markers settled for what ``target`` states about the install.

    Applied to every document a side is given, including one rebuilt from core metadata,
    so the decision procedure, the notices and the context all read the same claims.
    """
    if not isinstance(target, PyPITarget) or (
        target.extras is None and target.environment is None
    ):
        return document
    extras = (
        None
        if target.extras is None
        else frozenset(str(extra) for extra in target.extras)
    )
    environment = dict(target.environment or ())
    return replace(
        document,
        claims=tuple(
            replace(
                claim,
                condition=settle_marker(
                    claim.condition, extras=extras, environment=environment
                ),
            )
            if isinstance(claim, InstallationGate) and claim.condition is not None
            else claim
            for claim in document.claims
        ),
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

    builds: NodeBuilds | None = None
    match release:
        case RuntimeReleaseFound(released_at=released_at, builds=builds):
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
        builds=builds,
    )


def _end_of_life_notice(verdict: Verdict, runtime_side: _Collected) -> Notice | None:
    """Say so when a supported runtime's line was already past its end of life.

    vite 6.0.3 admits Node.js 18.20.0, and that answer is right; but the line reached
    end of life on 2025-04-30, which the caller planning on it needs as much as the range.
    Only a date the schedule had already reached when it was read counts, and only on a
    ``supported`` answer: elsewhere the range itself is the news, and the stale-floor rule
    already narrates an end of life that came before the package.
    """
    eol = runtime_side.eol
    as_of = runtime_side.eol_as_of
    if (
        not isinstance(verdict, Supported)
        or not isinstance(eol, EolPublished)
        or as_of is None
        or eol.at > as_of
    ):
        return None
    return Notice(code="runtime_end_of_life", detail=official_day(eol.at).isoformat())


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
                # Settled against the install the caller stated (or naming no
                # variable at all): say which way, so a reader of one constraint does
                # not have to evaluate the marker to know whether pip applies it.
                if condition.decidability == "always_false":
                    explanation += (
                        ". It does not hold for this install, so pip skips this "
                        "requirement."
                    )
                elif condition.decidability == "always_true":
                    explanation += (
                        ". It holds for this install, so pip applies this requirement."
                    )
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
