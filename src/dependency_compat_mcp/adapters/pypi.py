"""PyPI JSON API to claims.

The per-release endpoint ``/pypi/{name}/{version}/json`` is used rather than the project
endpoint because 03 [3] forbids substituting a nearby release: the URL names the exact
version, PyPI answers 404 when it does not exist, and the parser additionally rejects a
body whose ``info.name`` and ``info.version`` do not identify the requested release.
Missing, malformed or mismatched identity fields are lookup failures, not proof that
the release does not exist; only HTTP 404 establishes absence.

That identity check compares *meanings*, not spellings. The caller boundary's
no-silent-correction rule governs what a caller may type; it does not govern what PyPI
stores, and PyPI still serves releases published under a legacy but valid PEP 440
spelling. Holding registry metadata to the caller's rule would turn a perfectly usable
document into ``invalid_document``, so identity here is PEP 440 equality.

Which tier each field lands in is fixed by 03 "근거 티어" and is not a judgement call here:

* ``requires_python`` and ``requires_dist`` are tier A. Installers enforce them, so a
  violation really is "does not install".
* ``classifiers`` are tier C. They are an enumerated positive signal that cannot on its
  own support ``supported`` - and, per absolute rule 2, their *absence* proves nothing,
  which is why a missing classifier produces no claim at all rather than a negative one.

The project endpoint ``/pypi/{name}/json`` is read for one thing only: ``info.version``,
the release PyPI lists as the project's latest, which tells a caller whether a newer
declaring release exists to ask about. It never stands in for the exact release, and it is
read trimmed to ``info`` because the rest of it lists every file of every release.

Nothing here raises on bad registry data. An entry that cannot be parsed into a
trustworthy claim is skipped, because a guessed claim would be indistinguishable from a
declared one once it reaches the decision procedure.
"""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, assert_never

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

from dependency_compat_mcp.adapters.protocol import (
    LatestRelease,
    LatestReleaseFailed,
    LatestReleaseLookup,
    LookupFailed,
    ReleaseDocument,
    ReleaseLookup,
    ReleaseNotFound,
)
from dependency_compat_mcp.domain import versions
from dependency_compat_mcp.domain.claims import (
    Claim,
    Corroboration,
    Evidence,
    EvidenceId,
    Fetched,
    InstallationGate,
    NarrativeEvidence,
    SourceId,
    VersionConstraintEvidence,
    YankedInfo,
    analyse_marker,
)
from dependency_compat_mcp.domain.errors import InputError
from dependency_compat_mcp.domain.targets import (
    CanonicalName,
    Namespace,
    PyPITarget,
    Target,
    TargetId,
    parse_pypi_name,
)
from dependency_compat_mcp.domain.wheels import WheelTag, parse_wheel_filename
from dependency_compat_mcp.infra.http import (
    HttpFailed,
    HttpNotFound,
    HttpOk,
    JsonFetcher,
    build_url,
)

__all__ = ["PYPI_HOST", "PyPIAdapter"]

PYPI_HOST: Final = "pypi.org"

_PYTHON_RUNTIME: Final = TargetId(namespace="runtime", name=CanonicalName("python"))
_CLASSIFIER_PREFIX: Final = "Programming Language :: Python :: "
# Only dotted feature versions are enumerable support signals. A bare `3` says nothing
# about which 3.x releases were tested, and `3 :: Only` is a statement about Python 2.
_DOTTED_VERSION_RE: Final = re.compile(r"^\d+\.\d+$")


class PyPIAdapter:
    """Fetches and parses one PyPI release into domain values.

    Holds no state beyond its fetcher, so a single instance is safe to share across
    concurrent tool calls.
    """

    namespace: Namespace = "pypi"
    source_id: SourceId = "pypi_json"
    latest_source_id: SourceId = "pypi_latest"

    __slots__ = ("_fetcher",)

    def __init__(self, fetcher: JsonFetcher) -> None:
        self._fetcher = fetcher

    async def fetch_release(self, target: Target) -> ReleaseLookup:
        """Look up ``target`` and return a fully parsed document or a failure value."""
        if not isinstance(target, PyPITarget):
            return LookupFailed(target=target, detail="unsupported_namespace")

        url = release_url(target)
        result = await self._fetcher.get_json(url)
        match result:
            case HttpNotFound():
                return ReleaseNotFound(target=target)
            case HttpFailed(detail=detail):
                return LookupFailed(target=target, detail=detail)
            case HttpOk(payload=payload, retrieved_at=retrieved_at):
                return parse_release(target, payload, retrieved_at=retrieved_at)
            case _:  # pragma: no cover - exhaustive over HttpResult
                assert_never(result)

    async def fetch_latest(self, name: CanonicalName) -> LatestReleaseLookup:
        """Read the release PyPI lists as ``name``'s latest from the project endpoint.

        A 404 is a failure here, not an absence: this lookup follows an exact release
        that was just read, so a missing project says nothing about that release.
        """
        result = await self._fetcher.get_json(project_url(name), keep=PROJECT_KEYS)
        match result:
            case HttpNotFound():
                return LatestReleaseFailed(detail="not_found")
            case HttpFailed(detail=detail):
                return LatestReleaseFailed(detail=detail)
            case HttpOk(payload=payload):
                return parse_latest(name, payload)
            case _:  # pragma: no cover - exhaustive over HttpResult
                assert_never(result)


PROJECT_KEYS: Final = frozenset({"info"})


def project_url(name: CanonicalName) -> str:
    """The project endpoint, whose ``info`` describes the latest release."""
    return build_url(PYPI_HOST, "pypi", str(name), "json")


def parse_latest(name: CanonicalName, payload: object) -> LatestReleaseLookup:
    """Read ``info.version`` from a project document that names ``name``. Pure."""
    if not isinstance(payload, dict):
        return LatestReleaseFailed(detail="invalid_document")
    info = payload.get("info")
    if not isinstance(info, dict):
        return LatestReleaseFailed(detail="invalid_document")
    raw_name = info.get("name")
    version = info.get("version")
    if not isinstance(raw_name, str) or not isinstance(version, str) or not version:
        return LatestReleaseFailed(detail="invalid_document")
    try:
        if parse_pypi_name(raw_name) != name:
            return LatestReleaseFailed(detail="invalid_document")
        Version(version)
    except InputError, InvalidVersion:
        return LatestReleaseFailed(detail="invalid_document")
    return LatestRelease(version=version)


def release_url(target: PyPITarget) -> str:
    """The JSON endpoint for exactly this release."""
    return build_url(PYPI_HOST, "pypi", str(target.name), str(target.version), "json")


def project_page_url(target: PyPITarget) -> str:
    """The human-readable page for this release, used as ``evidence.url``.

    04 defines ``evidence.url`` as something the caller can open and check, so evidence
    points at the rendered project page rather than at the JSON document the server read.
    """
    return build_url(PYPI_HOST, "project", str(target.name), str(target.version)) + "/"


def parse_release(
    target: PyPITarget, payload: object, *, retrieved_at: datetime
) -> ReleaseLookup:
    """Turn a PyPI release document into claims, evidence and release facts.

    Pure: every input is a value, so the same fixture always produces the same output.
    """
    if not isinstance(payload, dict):
        return LookupFailed(target=target, detail="invalid_document")
    info = payload.get("info")
    if not isinstance(info, dict):
        # A missing `info` means we did not get a release document.
        return LookupFailed(target=target, detail="invalid_document")
    if not _matches_release_identity(info, target):
        return LookupFailed(target=target, detail="invalid_document")

    urls = payload.get("urls")
    files: Sequence[object] = urls if isinstance(urls, list) else ()

    claims: list[Claim] = []
    evidence: list[Evidence] = []
    context = _Context(
        target=target,
        title=f"Distribution metadata for {target.name} {target.version}",
        url=project_page_url(target),
        provenance=Fetched(retrieved_at=retrieved_at),
    )

    _add_requires_python(info, context, claims, evidence)
    _add_requires_dist(info, context, claims, evidence)
    _add_classifiers(info, context, claims, evidence)

    return ReleaseDocument(
        target=target,
        released_at=_earliest_upload(files),
        yanked=_yanked_info(info, files),
        claims=tuple(claims),
        evidence=tuple(evidence),
        # `null` is ambiguous on PyPI - no dependencies, or none recorded - so only a list
        # counts as a record. Reading `null` as "no dependencies" is what would be wrong.
        dependencies_recorded=isinstance(info.get("requires_dist"), list),
        wheel_tags=_wheel_tags(files, yanked=False),
        has_sdist=_has_sdist(files, yanked=False),
        yanked_wheel_tags=_wheel_tags(files, yanked=True),
        has_yanked_sdist=_has_sdist(files, yanked=True),
        files_retrieved_at=retrieved_at,
    )


def _file_entries(files: Sequence[object], *, yanked: bool) -> list[dict[str, object]]:
    """File entries whose ``yanked`` flag is ``yanked``.

    pip skips yanked files unless the requirement is an exact pin and every file that fits
    the interpreter is yanked, so the two sets are kept apart and weighed per runtime.
    """
    return [
        entry
        for entry in files
        if isinstance(entry, dict) and (entry.get("yanked") is True) is yanked
    ]


def _has_sdist(files: Sequence[object], *, yanked: bool) -> bool:
    return any(
        entry.get("packagetype") == "sdist"
        for entry in _file_entries(files, yanked=yanked)
    )


def _wheel_tags(files: Sequence[object], *, yanked: bool) -> tuple[WheelTag, ...]:
    tags: dict[WheelTag, None] = {}
    for entry in _file_entries(files, yanked=yanked):
        filename = entry.get("filename")
        if entry.get("packagetype") == "bdist_wheel" and isinstance(filename, str):
            tags.update(dict.fromkeys(parse_wheel_filename(filename)))
    return tuple(tags)


@dataclass(frozen=True, slots=True)
class _Context:
    """The per-document constants every evidence item shares."""

    target: PyPITarget
    title: str
    url: str
    provenance: Fetched


def _add_requires_python(
    info: dict[str, object],
    context: _Context,
    claims: list[Claim],
    evidence: list[Evidence],
) -> None:
    raw = info.get("requires_python")
    if not isinstance(raw, str) or not raw.strip():
        return
    identifier: EvidenceId = "pypi:requires_python"
    claims.append(
        InstallationGate(
            declared_about=_PYTHON_RUNTIME,
            # Verbatim: 04 hands this expression back to the caller, who must not have to
            # trust a re-serialisation of it.
            expression=raw,
            scheme="pep440",
            # `bounded_above` answers `None` for an unparseable specifier. Treating that
            # as "not bounded above" is the conservative reading: it keeps step 5 from
            # inferring a support statement from a range it could not analyse.
            bounded_above=versions.bounded_above(raw, "pep440") is True,
            lower_bound=versions.lower_bound(raw, "pep440"),
            condition=None,
            evidence_id=identifier,
        )
    )
    evidence.append(
        VersionConstraintEvidence(
            id=identifier,
            tier="A",
            source_type="registry_metadata",
            title=context.title,
            url=context.url,
            substantiates=(
                f"{context.target.name} {context.target.version} declares "
                f"Requires-Python {raw}."
            ),
            expression=raw,
            scheme="pep440",
            provenance=context.provenance,
        )
    )


def _add_requires_dist(
    info: dict[str, object],
    context: _Context,
    claims: list[Claim],
    evidence: list[Evidence],
) -> None:
    entries = info.get("requires_dist")
    if not isinstance(entries, list):
        return
    used: set[EvidenceId] = set()
    for entry in entries:
        if not isinstance(entry, str):
            continue
        try:
            requirement = Requirement(entry)
        except InvalidRequirement:
            # An entry that does not parse cannot become a trustworthy claim, and a
            # guessed one would be indistinguishable from a declared one downstream.
            continue
        try:
            dependency = parse_pypi_name(requirement.name)
        except InputError:
            continue

        # A direct reference identifies one artifact by URL, not a release range in PyPI.
        # Its empty ``specifier`` must not become an unconstrained gate about every
        # version of the named project, so the URL itself is the expression: it parses
        # as no range, and the gate decides nothing while still recording the dependency.
        direct_url = requirement.url
        expression = (
            direct_url if direct_url is not None else str(requirement.specifier)
        )
        identifier = _unique_id(f"pypi:requires_dist:{dependency}", used)
        marker = str(requirement.marker) if requirement.marker is not None else None
        claims.append(
            InstallationGate(
                declared_about=TargetId(namespace="pypi", name=dependency),
                # An empty specifier set is not "no constraint recorded": PEP 440 says it
                # admits every version, so it is a satisfied gate with no ceiling.
                expression=expression,
                scheme="pep440",
                bounded_above=versions.bounded_above(expression, "pep440") is True,
                lower_bound=versions.lower_bound(expression, "pep440"),
                condition=analyse_marker(marker) if marker is not None else None,
                evidence_id=identifier,
                not_a_range=direct_url is not None,
            )
        )
        evidence.append(
            VersionConstraintEvidence(
                id=identifier,
                tier="A",
                source_type="registry_metadata",
                title=context.title,
                url=context.url,
                # The verbatim entry keeps the marker visible, which 03 step 1 requires
                # for a claim that ends up `indeterminate`.
                substantiates=(
                    f"{context.target.name} {context.target.version} declares "
                    f"Requires-Dist: {entry}."
                ),
                expression=expression,
                scheme="pep440",
                provenance=context.provenance,
                marker=marker,
            )
        )


def _add_classifiers(
    info: dict[str, object],
    context: _Context,
    claims: list[Claim],
    evidence: list[Evidence],
) -> None:
    entries = info.get("classifiers")
    if not isinstance(entries, list):
        return
    enumerated = frozenset(_dotted_python_classifiers(entries))
    if not enumerated:
        return
    identifier: EvidenceId = "pypi:classifiers"
    claims.append(
        Corroboration(
            declared_about=_PYTHON_RUNTIME,
            enumerated_versions=enumerated,
            evidence_id=identifier,
        )
    )
    listed = ", ".join(sorted(enumerated, key=_feature_version_key))
    evidence.append(
        # Narrative, not VersionConstraintEvidence: an enumeration is not a range, and 03
        # keeps "carries no constraint" distinct from "carries an empty constraint".
        NarrativeEvidence(
            id=identifier,
            tier="C",
            source_type="registry_classifier",
            title=f"Trove classifiers for {context.target.name} {context.target.version}",
            url=context.url,
            substantiates=(
                f"{context.target.name} {context.target.version} lists Python "
                f"classifiers for {listed}."
            ),
            provenance=context.provenance,
        )
    )


def _dotted_python_classifiers(entries: Sequence[object]) -> Iterator[str]:
    for classifier in entries:
        if not isinstance(classifier, str) or not classifier.startswith(
            _CLASSIFIER_PREFIX
        ):
            continue
        remainder = classifier[len(_CLASSIFIER_PREFIX) :].strip()
        if _DOTTED_VERSION_RE.match(remainder):
            yield remainder


def _feature_version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _unique_id(base: EvidenceId, used: set[EvidenceId]) -> EvidenceId:
    """Keep ids unique when one package is required twice under different markers.

    Suffixes follow input order, so the ids are stable for a given document even though
    the response assembler renumbers them to ``evidence-N`` later.
    """
    if base not in used:
        used.add(base)
        return base
    suffix = 2
    while f"{base}#{suffix}" in used:
        suffix += 1
    identifier = f"{base}#{suffix}"
    used.add(identifier)
    return identifier


def _matches_release_identity(info: dict[str, object], target: PyPITarget) -> bool:
    """Does this document describe the release that was asked for?

    Both sides are compared after interpretation: ``canonicalize_name`` folds the
    project name, and PEP 440 equality decides the version. ``parse_pep440_version``
    is deliberately *not* used - it is the caller-input parser and rejects any spelling
    it would rewrite, which would discard a release PyPI genuinely published under an
    accepted non-canonical spelling such as ``v5.2.1``. Only a version ``packaging``
    cannot interpret at all leaves the document unidentifiable.
    """
    name = info.get("name")
    version = info.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        return False
    try:
        parsed_name = parse_pypi_name(name)
    except InputError:
        return False
    try:
        declared = Version(version)
    except InvalidVersion:
        return False
    return parsed_name == target.name and declared == target.version.parsed


def _earliest_upload(files: Sequence[object]) -> datetime | None:
    """The first moment any file of this release became available.

    The earliest upload is the release's publication instant; a later wheel added to the
    same release does not move when the release itself appeared, and 03 step 5 compares
    against that instant.
    """
    moments = [
        moment
        for moment in (
            _parse_timestamp(entry.get("upload_time_iso_8601"))
            for entry in files
            if isinstance(entry, dict)
        )
        if moment is not None
    ]
    return min(moments) if moments else None


def _parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    # PyPI publishes UTC; a naive value is normalised rather than left ambiguous, because
    # a naive datetime cannot be compared against the aware runtime release table.
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def _yanked_info(info: dict[str, object], files: Sequence[object]) -> YankedInfo | None:
    """Whether this release is withdrawn (PEP 592).

    ``info.yanked`` is the release-level flag. Files carry their own flags, so a release
    counts as yanked when every file is - a partially yanked release still has an
    installable file and is therefore not withdrawn.
    """
    if info.get("yanked") is True:
        return YankedInfo(reason=_reason(info.get("yanked_reason")))

    file_entries = [entry for entry in files if isinstance(entry, dict)]
    if file_entries and all(entry.get("yanked") is True for entry in file_entries):
        reasons = [_reason(entry.get("yanked_reason")) for entry in file_entries]
        return YankedInfo(reason=next((reason for reason in reasons if reason), None))
    return None


def _reason(raw: object) -> str | None:
    return raw if isinstance(raw, str) and raw else None
