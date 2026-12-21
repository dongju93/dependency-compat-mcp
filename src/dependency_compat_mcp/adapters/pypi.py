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

When ``requires_dist`` is ``null`` the JSON document leaves the dependency list unknown,
because PyPI fills it from whichever file was uploaded first. The wheels' own core metadata
settles it: pypi.org lists a digest for each wheel's ``METADATA`` file (PEP 658 / PEP 714)
and serves it from files.pythonhosted.org next to the wheel. That file is read only in that
case, only when its digest matches the listed one, and its ``Requires-Dist`` entries become
the same tier A claims, citing the file.

Nothing here raises on bad registry data. An entry that cannot be parsed into a
trustworthy claim is skipped, because a guessed claim would be indistinguishable from a
declared one once it reaches the decision procedure.
"""

import hashlib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.parser import BytesParser
from email.policy import compat32
from typing import Final, assert_never
from urllib.parse import urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
)
from packaging.utils import parse_wheel_filename as parse_wheel_name
from packaging.version import InvalidVersion, Version

from dependency_compat_mcp.adapters.protocol import (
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
from dependency_compat_mcp.domain.wheels import (
    IndexFile,
    WheelTag,
    parse_wheel_filename,
)
from dependency_compat_mcp.infra.http import (
    BytesFetcher,
    HttpBytesOk,
    HttpFailed,
    HttpNotFound,
    HttpOk,
    JsonFetcher,
    build_url,
)

__all__ = [
    "FILES_HOST",
    "PYPI_HOST",
    "PyPIAdapter",
    "agreed_requirements",
    "parse_index_files",
    "with_core_metadata",
]

PYPI_HOST: Final = "pypi.org"
FILES_HOST: Final = "files.pythonhosted.org"
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_HASH_DIR_RE: Final = re.compile(r"^[0-9a-f]+$")
# A header line break followed by whitespace continues the same value (RFC 5322 folding).
_FOLD_RE: Final = re.compile(r"\r?\n[ \t]+")

_PYTHON_RUNTIME: Final = TargetId(namespace="runtime", name=CanonicalName("python"))
_CLASSIFIER_PREFIX: Final = "Programming Language :: Python :: "
# Only dotted feature versions are enumerable support signals. A bare `3` says nothing
# about which 3.x releases were tested, and `3 :: Only` is a statement about Python 2.
_DOTTED_VERSION_RE: Final = re.compile(r"^\d+\.\d+$")
# `extra == "socks"` or `"socks" == extra` inside a Requires-Dist marker.
_MARKER_EXTRA_RE: Final = re.compile(
    r"""\bextra\s*==\s*(['"])(?P<a>[^'"]+)\1|(['"])(?P<b>[^'"]+)\3\s*==\s*extra\b"""
)


class PyPIAdapter:
    """Fetches and parses one PyPI release into domain values.

    Holds no state beyond its fetcher, so a single instance is safe to share across
    concurrent tool calls.
    """

    namespace: Namespace = "pypi"
    source_id: SourceId = "pypi_json"
    latest_source_id: SourceId = "pypi_latest"
    core_metadata_source_id: SourceId = "pypi_core_metadata"
    project_status_source_id: SourceId = "pypi_project_status"
    index_files_source_id: SourceId = "pypi_index_files"

    __slots__ = ("_fetcher", "_files")

    def __init__(self, fetcher: JsonFetcher, files: BytesFetcher | None = None) -> None:
        self._fetcher = fetcher
        # Without a file fetcher the JSON document is all there is, as before.
        self._files = files

    @property
    def reads_core_metadata(self) -> bool:
        """Whether this adapter can read wheel core metadata at all."""
        return self._files is not None

    async def fetch_core_metadata(self, ref: CoreMetadataRef) -> CoreMetadataLookup:
        """Read one wheel's core metadata and return its ``Requires-Dist`` entries.

        The bytes must hash to the digest pypi.org listed, so what is cited is exactly the
        file PyPI published for that wheel, and a 404 is a failure rather than an absence:
        pypi.org already said the file exists.
        """
        if self._files is None:
            return CoreMetadataFailed(detail="unsupported")
        result = await self._files.get_bytes(ref.url)
        match result:
            case HttpNotFound():
                return CoreMetadataFailed(detail="not_found")
            case HttpFailed(detail=detail):
                return CoreMetadataFailed(detail=detail)
            case HttpBytesOk(body=body, retrieved_at=retrieved_at):
                return parse_core_metadata(ref, body, retrieved_at=retrieved_at)
            case _:  # pragma: no cover - exhaustive over HttpBytesResult
                assert_never(result)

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

    async def fetch_project_status(self, name: CanonicalName) -> ProjectStatusLookup:
        """Read the PEP 792 project status from the JSON simple index.

        Only ``project-status`` and the PEP 700 ``versions`` list are kept: the rest of
        the page lists every file the project ever uploaded, which this lookup does not
        need. A 404 is a failure, as for the
        latest pointer: it follows a release that was just read.
        """
        url = project_status_url(name)
        result = await self._fetcher.get_json(url, keep=_STATUS_KEYS)
        match result:
            case HttpNotFound():
                return ProjectStatusFailed(detail="not_found")
            case HttpFailed(detail=detail):
                return ProjectStatusFailed(detail=detail)
            case HttpOk(payload=payload, retrieved_at=retrieved_at):
                return parse_project_status(payload, url=url, retrieved_at=retrieved_at)
            case _:  # pragma: no cover - exhaustive over HttpResult
                assert_never(result)

    async def fetch_index_files(self, name: CanonicalName) -> IndexFilesLookup:
        """Read every file the JSON simple index lists for ``name``.

        Each file carries its PEP 700 ``upload-time`` and its ``requires-python``, and the
        file name says which version it belongs to and where a wheel installs. Only
        ``name`` and ``files`` are kept, under the trimmed-read ceiling; a project whose
        file list alone passes the per-value limit is not read. A 404 is a failure, as for
        the project status read from the same page.
        """
        url = project_status_url(name)
        result = await self._fetcher.get_json(url, keep=_FILE_KEYS)
        match result:
            case HttpNotFound():
                return IndexFilesFailed(detail="not_found")
            case HttpFailed(detail=detail):
                return IndexFilesFailed(detail=detail)
            case HttpOk(payload=payload):
                return parse_index_files(name, payload)
            case _:  # pragma: no cover - exhaustive over HttpResult
                assert_never(result)


PROJECT_KEYS: Final = frozenset({"info"})
_STATUS_KEYS: Final = frozenset({"project-status", "name", "versions"})
_FILE_KEYS: Final = frozenset({"name", "files"})
# PEP 792's statuses. An index that names another is a document this server cannot read.
PROJECT_STATUSES: Final = frozenset({"active", "archived", "deprecated", "quarantined"})
# PEP 691 content negotiation by query string, which PyPI honours only unescaped: the
# fetcher sends no Accept header of its own.
_SIMPLE_JSON_FORMAT: Final = "?format=application/vnd.pypi.simple.v1+json"


def project_status_url(name: CanonicalName) -> str:
    """The project's page in the JSON simple index, which states its PEP 792 status."""
    return build_url(PYPI_HOST, "simple", str(name), "") + _SIMPLE_JSON_FORMAT


def parse_project_status(
    payload: object, *, url: str, retrieved_at: datetime
) -> ProjectStatusLookup:
    """Read ``project-status`` from a simple-index page. Pure.

    PEP 792: a page without ``project-status`` describes an active project. A status
    that is not a string naming one of the four, or a ``reason`` that is not a string, is
    an invalid document rather than a guess.
    """
    if not isinstance(payload, dict):
        return ProjectStatusFailed(detail="invalid_document")
    listed = payload.get("versions")
    versions = (
        tuple(listed)
        if isinstance(listed, list) and all(isinstance(v, str) for v in listed)
        else None
    )
    raw = payload.get("project-status")
    if raw is None:
        return ProjectStatus(
            status="active",
            reason=None,
            url=url,
            retrieved_at=retrieved_at,
            versions=versions,
        )
    if not isinstance(raw, dict):
        return ProjectStatusFailed(detail="invalid_document")
    status, reason = raw.get("status"), raw.get("reason")
    if not isinstance(status, str) or status not in PROJECT_STATUSES:
        return ProjectStatusFailed(detail="invalid_document")
    if reason is not None and not isinstance(reason, str):
        return ProjectStatusFailed(detail="invalid_document")
    return ProjectStatus(
        status=status,
        reason=reason.strip() or None if reason is not None else None,
        url=url,
        retrieved_at=retrieved_at,
        versions=versions,
    )


def parse_index_files(name: CanonicalName, payload: object) -> IndexFilesLookup:
    """The wheels and sdists a simple-index page for ``name`` lists. Pure.

    The page must name the project that was asked for, so another project's files are
    never lent to this one. A file's version comes from its wheel or sdist name, which
    must name the same project; any other file - an egg, an installer, a name that does
    not parse - is left out. A file without a readable ``upload-time`` is kept undated,
    and a ``yanked`` value other than ``false`` marks it yanked (PEP 592: it is either
    ``true`` or the reason).
    """
    if not isinstance(payload, dict):
        return IndexFilesFailed(detail="invalid_document")
    raw_name = payload.get("name")
    entries = payload.get("files")
    if not isinstance(raw_name, str) or not isinstance(entries, list):
        return IndexFilesFailed(detail="invalid_document")
    try:
        if parse_pypi_name(raw_name) != name:
            return IndexFilesFailed(detail="invalid_document")
    except InputError:
        return IndexFilesFailed(detail="invalid_document")
    files: list[IndexFile] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        filename = entry.get("filename")
        version = _file_version(filename, str(name))
        if version is None or not isinstance(filename, str):
            continue
        requires_python = entry.get("requires-python")
        yanked = entry.get("yanked")
        files.append(
            IndexFile(
                version=version,
                uploaded=_parse_timestamp(entry.get("upload-time")),
                requires_python=(
                    requires_python
                    if isinstance(requires_python, str) and requires_python
                    else None
                ),
                yanked=yanked is not None and yanked is not False,
                tags=(
                    parse_wheel_filename(filename)
                    if filename.endswith(".whl")
                    else None
                ),
            )
        )
    return IndexFiles(files=tuple(files))


def _file_version(filename: object, project: str) -> str | None:
    """The normalised version a wheel or sdist of ``project`` is named for, or ``None``."""
    if not isinstance(filename, str):
        return None
    try:
        if filename.endswith(".whl"):
            parsed_name, version, _, _ = parse_wheel_name(filename)
        else:
            parsed_name, version = parse_sdist_filename(filename)
    except InvalidWheelFilename, InvalidSdistFilename, InvalidVersion:
        return None
    return str(version) if canonicalize_name(parsed_name) == project else None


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
        core_metadata=(
            ()
            if isinstance(info.get("requires_dist"), list)
            else _core_metadata_refs(files)
        ),
        wheel_tags=_wheel_tags(files, yanked=False),
        has_sdist=_has_sdist(files, yanked=False),
        yanked_wheel_tags=_wheel_tags(files, yanked=True),
        has_yanked_sdist=_has_sdist(files, yanked=True),
        files_retrieved_at=retrieved_at,
        declares_nothing=_declares_nothing(info),
        provided_extras=_provided_extras(info),
    )


def _provided_extras(info: dict[str, object]) -> frozenset[str] | None:
    """Provides-Extra together with every extra a Requires-Dist marker names.

    Older metadata can use an extra in a marker without listing it in Provides-Extra, so
    the union is taken. Either list unrecorded, or an empty Provides-Extra (which cannot be
    told apart from metadata that predates the field), leaves the answer unknown.
    """
    provides, requires = info.get("provides_extra"), info.get("requires_dist")
    if not isinstance(provides, list) or not provides or not isinstance(requires, list):
        return None
    names = {str(canonicalize_name(item)) for item in provides if isinstance(item, str)}
    for item in requires:
        if isinstance(item, str):
            names.update(
                str(canonicalize_name(match["a"] or match["b"]))
                for match in _MARKER_EXTRA_RE.finditer(item)
            )
    return frozenset(names)


def _declares_nothing(info: dict[str, object]) -> bool:
    """A recorded, empty ``requires_dist`` and no ``requires_python``.

    ``requires_dist: null`` is "not recorded", never "empty", so it does not count.
    """
    requires_python = info.get("requires_python")
    return info.get("requires_dist") == [] and not (
        isinstance(requires_python, str) and requires_python.strip()
    )


# A release's wheels may record different dependencies (the core metadata specification
# allows it), so the list is read from one wheel per group a wheel can differ by in
# practice - its operating system and its Python major version - and more groups than this
# are not read at all rather than read in part.
MAX_CORE_METADATA_FILES: Final = 6


def _core_metadata_refs(files: Sequence[object]) -> tuple[CoreMetadataRef, ...]:
    """One readable wheel for every (operating system, Python major) group, or nothing.

    Every unyanked wheel counts toward the groups, readable or not: a group whose wheels
    list no core metadata (or whose URL does not have PyPI's shape) leaves the set unable
    to speak for the whole release, so nothing is returned. Within a group the first
    readable wheel is used.

    Each URL is rebuilt from the wheel URL's path segments - ``/packages/<hash
    path>/<file>`` on PyPI's file host - and the listed file name, so nothing in the
    document chooses the host or adds to the path.
    """
    groups: set[tuple[str, str]] = set()
    chosen: dict[tuple[str, str], CoreMetadataRef] = {}
    refs: list[CoreMetadataRef] = []
    for entry in _file_entries(files, yanked=False):
        filename = entry.get("filename")
        if entry.get("packagetype") != "bdist_wheel" or not isinstance(filename, str):
            continue
        covered = {_wheel_group(tag) for tag in parse_wheel_filename(filename)}
        groups |= covered
        if covered <= chosen.keys():
            continue
        ref = _core_metadata_ref(entry, filename)
        if ref is None:
            continue
        refs.append(ref)
        chosen.update(dict.fromkeys(covered - chosen.keys(), ref))
    if not refs or groups - chosen.keys() or len(refs) > MAX_CORE_METADATA_FILES:
        return ()
    return tuple(refs)


def _wheel_group(tag: WheelTag) -> tuple[str, str]:
    """The operating system and Python major version a wheel tag is built for."""
    platform = tag.platform
    if platform == "any":
        system = "any"
    elif platform.startswith(("manylinux", "musllinux", "linux_")):
        system = "linux"
    elif platform.startswith("macosx_"):
        system = "macos"
    elif platform.startswith("win"):
        system = "windows"
    else:
        system = platform.split("_", 1)[0]
    major = re.search(r"\d", tag.python)
    return system, major.group() if major else ""


def _core_metadata_ref(
    entry: dict[str, object], filename: str
) -> CoreMetadataRef | None:
    """The core metadata file pypi.org lists for one wheel entry, if it can be read."""
    url = entry.get("url")
    listed = entry.get("core-metadata", entry.get("data-dist-info-metadata"))
    if not isinstance(url, str) or not isinstance(listed, dict):
        return None
    digest = listed.get("sha256")
    if not isinstance(digest, str) or _SHA256_RE.match(digest) is None:
        return None
    segments = _wheel_path_segments(url, filename)
    if segments is None:
        return None
    return CoreMetadataRef(
        filename=filename,
        url=build_url(FILES_HOST, *segments[:-1], f"{filename}.metadata"),
        sha256=digest,
    )


def _wheel_path_segments(url: str, filename: str) -> tuple[str, ...] | None:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != FILES_HOST
        or parts.query
        or parts.fragment
    ):
        return None
    segments = tuple(parts.path.split("/")[1:])
    if (
        len(segments) < 3
        or segments[0] != "packages"
        or segments[-1] != filename
        or not filename.endswith(".whl")
        or "/" in filename
        or not all(_HASH_DIR_RE.match(segment) for segment in segments[1:-1])
    ):
        return None
    return segments


def parse_core_metadata(
    ref: CoreMetadataRef, body: bytes, *, retrieved_at: datetime
) -> CoreMetadataLookup:
    """Check ``body`` against the listed digest and read its ``Requires-Dist`` headers. Pure."""
    if hashlib.sha256(body).hexdigest() != ref.sha256:
        return CoreMetadataFailed(detail="digest_mismatch")
    # Only the headers matter; the description that follows them can be long.
    message = BytesParser(policy=compat32).parsebytes(body, headersonly=True)
    if message.get("Name") is None or message.get("Version") is None:
        return CoreMetadataFailed(detail="invalid_document")
    entries = message.get_all("Requires-Dist") or []
    return CoreMetadata(
        ref=ref,
        # `compat32` hands back a `Header` for a value it could not decode as ASCII, and
        # keeps a folded value's line breaks, which no requirement parser accepts.
        requires_dist=tuple(
            _FOLD_RE.sub(" ", entry).strip() for entry in map(str, entries)
        ),
        retrieved_at=retrieved_at,
    )


def agreed_requirements(read: Sequence[CoreMetadata]) -> tuple[CoreMetadata, bool]:
    """The requirements every wheel's core metadata records alike, and whether that is all.

    Requirements are compared per package: a package every file names with the same
    entries is declared by the whole release and kept, in the first file's order. A package
    some files name differently, or only some name, is declared for some installs only,
    and which ones the files do not say, so it is dropped. The flag is true only when no
    package was dropped, so the list is the release's whole dependency list. Pure.
    """
    by_file = [_entries_by_package(metadata.requires_dist) for metadata in read]
    first = by_file[0]
    packages = set().union(*by_file)
    agreed = {
        package
        for package in packages
        if all(entries.get(package) == first.get(package) for entries in by_file)
    }
    kept = tuple(
        entry for entry in read[0].requires_dist if _package_of(entry) in agreed
    )
    return replace(read[0], requires_dist=kept), agreed == packages


def _entries_by_package(entries: Sequence[str]) -> dict[str, frozenset[str]]:
    grouped: dict[str, set[str]] = {}
    for entry in entries:
        grouped.setdefault(_package_of(entry), set()).add(entry)
    return {package: frozenset(group) for package, group in grouped.items()}


def _package_of(entry: str) -> str:
    """The normalised package an entry names, or the entry itself if it does not parse."""
    try:
        return canonicalize_name(Requirement(entry).name)
    except InvalidRequirement:
        return entry


def with_core_metadata(
    document: ReleaseDocument, metadata: CoreMetadata, *, complete: bool = True
) -> ReleaseDocument:
    """``document`` with the dependency list its wheels' core metadata records. Pure.

    The new claims cite the metadata file, not the JSON document, and sit where a recorded
    ``requires_dist`` would: after ``Requires-Python``, before the classifiers. With
    ``complete`` false the wheels agreed on these requirements only, so the release's
    dependency list stays unrecorded and a package missing from it is not ruled out.
    """
    target = document.target
    if not isinstance(target, PyPITarget):
        return document
    claims: list[Claim] = []
    evidence: list[Evidence] = []
    _add_requires_dist(
        {"requires_dist": list(metadata.requires_dist)},
        _Context(
            target=target,
            title=f"Core metadata of {metadata.ref.filename}",
            url=metadata.ref.url,
            provenance=Fetched(retrieved_at=metadata.retrieved_at),
        ),
        claims,
        evidence,
    )
    head = tuple(
        claim
        for claim in document.claims
        if isinstance(claim, InstallationGate)
        and claim.declared_about == _PYTHON_RUNTIME
    )
    tail = tuple(claim for claim in document.claims if claim not in head)
    python_ids = {claim.evidence_id for claim in head}
    evidence_head = tuple(item for item in document.evidence if item.id in python_ids)
    evidence_tail = tuple(
        item for item in document.evidence if item.id not in python_ids
    )
    return replace(
        document,
        claims=(*head, *claims, *tail),
        evidence=(*evidence_head, *evidence, *evidence_tail),
        dependencies_recorded=complete,
        core_metadata=(),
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
            declared_in="Requires-Python",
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
                declared_in="Requires-Dist",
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
