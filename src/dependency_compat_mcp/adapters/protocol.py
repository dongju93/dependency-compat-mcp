"""What every registry adapter returns, and the three ways a lookup can end.

03 [3] and [4] draw the line this module encodes: an adapter finishes parsing, so nothing
downstream ever sees a ``dict`` or an HTTP response, and a lookup failure arrives as a
*value* so that the decision procedure has to handle it explicitly rather than inherit it
from a caught exception.

:class:`ReleaseDocument` carries claims and evidence together because the two are only
meaningful as a pair: every ``Claim.evidence_id`` must resolve inside the same document.
:func:`evidence_index` is how a caller checks that, and it is why the referential
integrity check in 03 [6] can be a lookup rather than a search.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, assert_never

from dependency_compat_mcp.domain.claims import (
    Claim,
    CompatibilityStatement,
    Corroboration,
    DeprecatedInfo,
    Evidence,
    EvidenceId,
    InstallationGate,
    SourceId,
    YankedInfo,
)
from dependency_compat_mcp.domain.targets import (
    CanonicalName,
    Namespace,
    Target,
    TargetId,
)
from dependency_compat_mcp.domain.wheels import IndexFile, WheelTag

__all__ = [
    "AliasedDependency",
    "BundledDependency",
    "CoreMetadata",
    "CoreMetadataFailed",
    "CoreMetadataLookup",
    "CoreMetadataRef",
    "DevDependency",
    "IndexFiles",
    "IndexFilesFailed",
    "IndexFilesLookup",
    "LatestRelease",
    "LatestReleaseFailed",
    "LatestReleaseLookup",
    "LookupFailed",
    "PlatformRestriction",
    "ProjectStatus",
    "ProjectStatusFailed",
    "ProjectStatusLookup",
    "PublishTimes",
    "PublishTimesFailed",
    "PublishTimesLookup",
    "RegistryAdapter",
    "ReleaseDocument",
    "ReleaseLookup",
    "ReleaseNotFound",
    "UnrangedOptionalPeer",
    "claim_declared_about",
    "evidence_index",
    "select_claims",
]


@dataclass(frozen=True, slots=True)
class AliasedDependency:
    """An npm dependency that installs ``package`` under the folder name ``alias``.

    The package's code reaches that copy as ``alias``, so the range says nothing about which
    ``package`` release satisfies an import of ``package`` itself.
    """

    alias: str
    package: CanonicalName
    expression: str
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class UnrangedOptionalPeer:
    """An npm package named only in ``peerDependenciesMeta``, as an optional peer.

    typescript-eslint 8.15.0 lists ``typescript`` there with ``optional: true`` and puts no
    entry for it in ``peerDependencies``. npm builds peer edges from ``peerDependencies``
    alone, so the name gates nothing; it is still the publisher saying the package works
    with that peer, without saying which versions.
    """

    package: CanonicalName
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class DevDependency:
    """An npm package the release lists in ``devDependencies``.

    eslint-plugin-react 7.37.2 lists ``eslint`` there as well as among its peers, and many
    libraries list ``typescript`` there and nowhere else. npm installs these only when the
    package itself is the project being installed, never for a project that depends on it,
    so the range gates nothing for that project. It says what the publisher developed and
    tested against, which is why it is kept and reported, never evaluated.
    """

    package: CanonicalName
    expression: str
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class BundledDependency:
    """An npm dependency the release ships inside its own tarball.

    npm 10.9.0 lists ``semver`` in ``bundleDependencies``: installing npm unpacks the copy
    that was bundled at publish time instead of resolving the ``dependencies`` range
    against the registry.
    """

    package: CanonicalName
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class PlatformRestriction:
    """The platforms an npm release's manifest lets it install on (``os``, ``cpu``, ``libc``).

    fsevents 2.3.3 lists ``"os": ["darwin"]``: npm refuses it elsewhere with
    ``EBADPLATFORM``, and skips it when it is an optional dependency. Each field keeps the
    publisher's entries, negations (``!win32``) included; an empty field restricts nothing.
    """

    os: tuple[str, ...]
    cpu: tuple[str, ...]
    libc: tuple[str, ...]
    evidence: Evidence

    def render(self) -> str:
        """``os: darwin; cpu: x64, arm64`` - the fields that restrict, in npm's order."""
        return "; ".join(
            f"{field}: {', '.join(values)}"
            for field, values in (
                ("os", self.os),
                ("cpu", self.cpu),
                ("libc", self.libc),
            )
            if values
        )


@dataclass(frozen=True, slots=True)
class CoreMetadataRef:
    """A wheel's core metadata file, as pypi.org lists it (PEP 658 / PEP 714).

    ``url`` is built from validated path segments, never copied from the document, and
    ``sha256`` is the digest pypi.org gives for that file: what is read must match it.
    """

    filename: str
    url: str
    sha256: str


@dataclass(frozen=True, slots=True)
class CoreMetadata:
    """The ``Requires-Dist`` entries of one wheel's core metadata, verbatim."""

    ref: CoreMetadataRef
    requires_dist: tuple[str, ...]
    retrieved_at: datetime


@dataclass(frozen=True, slots=True)
class CoreMetadataFailed:
    """The core metadata could not be read or did not match. ``detail`` is a stable code."""

    detail: str


type CoreMetadataLookup = CoreMetadata | CoreMetadataFailed


@dataclass(frozen=True, slots=True)
class ReleaseDocument:
    """One exact release, fully parsed.

    ``claims`` holds *every* claim the release declares, not only those about some
    counterpart, because the same document also feeds ``get_compatibility_context``, which
    reports all declared constraints. Filtering to a counterpart is
    :func:`select_claims`'s job and stays a pure function.
    """

    target: Target
    released_at: datetime | None
    yanked: YankedInfo | None
    claims: tuple[Claim, ...]
    evidence: tuple[Evidence, ...]
    # npm only. PyPI has no deprecation field; its withdrawal state is `yanked`.
    deprecated: DeprecatedInfo | None = None
    # False when the document does not record the release's dependency list at all, as
    # opposed to recording an empty one. PyPI's JSON gives `requires_dist: null` for many
    # older releases that do have dependencies (pandas 0.20.0 needs numpy), because it
    # reads metadata from whichever file was uploaded first. Without this flag such a
    # release would be reported as declaring no relationship to its own dependencies.
    dependencies_recorded: bool = True
    # PyPI only, and only while `dependencies_recorded` is false: wheels whose own core
    # metadata can settle the dependency list that the JSON document leaves out. Metadata
    # may differ between a release's wheels, so there is one wheel for every operating
    # system and Python major version the release's wheels cover, and the list is taken
    # only when all of them record the same one. Empty when no such set can be read.
    core_metadata: tuple[CoreMetadataRef, ...] = ()
    # PyPI only: the interpreter/ABI tags of every wheel that is not yanked, and whether a
    # source distribution is. Empty for a registry that ships no built files.
    wheel_tags: tuple[WheelTag, ...] = ()
    has_sdist: bool = False
    # The same for yanked files. pip skips them, except for an exact pin when every file
    # that fits the interpreter is yanked - which is the question this service answers.
    yanked_wheel_tags: tuple[WheelTag, ...] = ()
    has_yanked_sdist: bool = False
    # PyPI only: when the file list above was read, so evidence about the files can cite
    # the same fetch even when the release declares nothing else.
    files_retrieved_at: datetime | None = None
    # PyPI only: the extras the release provides, PEP 685-normalised - its Provides-Extra
    # plus any extra its Requires-Dist markers name. `None` when either list is unrecorded,
    # because then an extra missing from it may still exist.
    provided_extras: frozenset[str] | None = None
    # npm only: dependencies installed under another name (`"string-width-cjs":
    # "npm:string-width@^4.2.0"`). They are not gates on the package's own name, so they
    # carry no claim; the evidence travels with them and is cited only when reported.
    aliases: tuple[AliasedDependency, ...] = ()
    # npm only: optional peers named in `peerDependenciesMeta` with no range anywhere.
    unranged_optional_peers: tuple[UnrangedOptionalPeer, ...] = ()
    # npm only: dependencies shipped inside the package (`bundleDependencies`).
    bundled: tuple[BundledDependency, ...] = ()
    # npm only: `devDependencies` entries that install a package of their own name.
    dev_dependencies: tuple[DevDependency, ...] = ()
    # npm only: the `os`, `cpu` and `libc` fields, when any of them restricts.
    platform: PlatformRestriction | None = None
    # True when every field the server reads for constraints was present-and-empty or
    # absent: npm `dependencies`, `peerDependencies`, `optionalDependencies` and
    # `engines.node`; PyPI `Requires-Python` and a *recorded* `Requires-Dist`. It is read
    # from the fields themselves, not from `claims`, because some entries carry no claim
    # (an npm alias of another package, an unparseable name) and are still declarations.
    declares_nothing: bool = False


@dataclass(frozen=True, slots=True)
class ReleaseNotFound:
    """The registry answered, and this exact release does not exist.

    Distinct from :class:`LookupFailed` because 03 step 0 checks failure *before* absence:
    reporting a failed lookup as absence would turn "we could not look" into "it is not
    there".
    """

    target: Target


@dataclass(frozen=True, slots=True)
class LookupFailed:
    """The registry could not be consulted. ``detail`` is a stable code, never prose.

    The codes are the ones :mod:`dependency_compat_mcp.infra.http` produces, plus
    ``invalid_document`` (a 2xx body that is not the shape the registry documents) and
    ``unsupported_namespace`` (an adapter was handed a target it does not serve).
    """

    target: Target
    detail: str


type ReleaseLookup = ReleaseDocument | ReleaseNotFound | LookupFailed


@dataclass(frozen=True, slots=True)
class LatestRelease:
    """The version a registry currently marks as a package's latest release.

    Kept as the registry wrote it. It is a pointer that moves, read only to tell a caller
    whether a newer declaring release exists to ask about, so it never reaches a verdict.
    """

    version: str


@dataclass(frozen=True, slots=True)
class LatestReleaseFailed:
    """The latest-release pointer could not be read. ``detail`` is a stable code."""

    detail: str


type LatestReleaseLookup = LatestRelease | LatestReleaseFailed


@dataclass(frozen=True, slots=True)
class ProjectStatus:
    """The PEP 792 status PyPI's index states for a whole project.

    ``status`` is one of ``active``, ``archived``, ``deprecated`` and ``quarantined``; an
    index that states none means ``active``. ``reason`` is the maintainers' own words,
    verbatim, when the index carries them. ``url`` is the page the status was read from.
    """

    status: str
    reason: str | None
    url: str
    retrieved_at: datetime
    # The page's PEP 700 ``versions`` list, every version with a file on the index. None
    # when the page carries no well-formed list, which says nothing about the status.
    versions: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ProjectStatusFailed:
    """The project status could not be read. ``detail`` is a stable code."""

    detail: str


type ProjectStatusLookup = ProjectStatus | ProjectStatusFailed


@dataclass(frozen=True, slots=True)
class PublishTimes:
    """Publication instants by exact version string, read from a registry's release list.

    npm: the packument's ``time`` map, without its ``created`` and ``modified`` keys.
    PyPI: the earliest upload of each version's files on the JSON simple index, keyed by
    the normalised version. An entry that does not parse is dropped rather than guessed.
    """

    by_version: Mapping[str, datetime]
    # The packument's `dist-tags.latest`, the release `npm install <name>` picks. None
    # when the document names none, which is not a failure of the time map beside it.
    latest: str | None = None

    def at(self, version: str) -> datetime | None:
        return self.by_version.get(version)


@dataclass(frozen=True, slots=True)
class PublishTimesFailed:
    """The release dates could not be read. ``detail`` is a stable code."""

    detail: str


type PublishTimesLookup = PublishTimes | PublishTimesFailed


@dataclass(frozen=True, slots=True)
class IndexFiles:
    """Every file the JSON simple index lists for a project, as the index states it."""

    files: tuple[IndexFile, ...]


@dataclass(frozen=True, slots=True)
class IndexFilesFailed:
    """The file list could not be read. ``detail`` is a stable code."""

    detail: str


type IndexFilesLookup = IndexFiles | IndexFilesFailed


class RegistryAdapter(Protocol):
    """The single shape every registry source satisfies.

    ``source_id`` is here so the caller can build a ``SourceCheck`` from the adapter that
    produced the result. If the adapter did not carry it, the value reported in
    ``sources_checked`` would be re-derived at the call site and could drift from the
    source actually consulted - exactly what 03 [3] forbids.
    """

    namespace: Namespace
    source_id: SourceId

    async def fetch_release(self, target: Target) -> ReleaseLookup: ...


def evidence_index(document: ReleaseDocument) -> dict[EvidenceId, Evidence]:
    """Index a document's evidence by id, for referential-integrity checks and assembly.

    Adapters guarantee ids are unique within a document, so this never loses an entry;
    a shrinking index would mean an adapter broke that guarantee.
    """
    return {item.id: item for item in document.evidence}


def claim_declared_about(claim: Claim) -> TargetId:
    """The identity a claim speaks about, across all three tiers."""
    match claim:
        case InstallationGate(declared_about=declared_about):
            return declared_about
        case CompatibilityStatement(declared_about=declared_about):
            return declared_about
        case Corroboration(declared_about=declared_about):
            return declared_about
        case _:  # pragma: no cover - exhaustive over the Claim sum type
            assert_never(claim)


def select_claims(
    document: ReleaseDocument, declared_about: TargetId
) -> tuple[Claim, ...]:
    """Every claim in ``document`` that is about ``declared_about``, in document order.

    Pure, and order-preserving: 03 [6] requires the same inputs to serialise to the same
    bytes, so selection must not reorder what the adapter produced.
    """
    return tuple(
        claim
        for claim in document.claims
        if claim_declared_about(claim) == declared_about
    )
