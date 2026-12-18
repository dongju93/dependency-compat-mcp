"""npm registry exact-version manifests to claims.

The registry's ``/<package>/<version>`` endpoint returns the manifest for one exact
release, so the adapter fetches that document directly. Nothing else is accepted: no
dist-tag and no nearest match. A 404 is :class:`ReleaseNotFound`, including a release that
has been unpublished and can no longer be installed.

Unlike a full packument, the exact-version document has no ``time`` map, so
:meth:`NpmAdapter.fetch_release` leaves ``released_at`` as ``None``. The publication
instant lives only in the packument (``/<package>``), whose ``time`` map the registry
documents as the time each version was published. That document grows with every release
a package has ever had, so it is read by :meth:`NpmAdapter.fetch_publish_times` only when
a verdict actually waits on release order, or when an open upper bound makes the
package's ``latest`` dist-tag worth reporting. It is read trimmed to :data:`PACKUMENT_KEYS`,
under the larger ceiling :data:`~dependency_compat_mcp.infra.http.MAX_TRIMMED_RESPONSE_BYTES`
that such a read allows: the rest of the document is skipped without being parsed, so
its size costs bytes and never an object tree. A packument past even that ceiling leaves the
order unavailable.

The tier split here is the one 03 argues for explicitly:

* ``dependencies``, ``optionalDependencies`` and ``peerDependencies`` are tier A. A
  resolver enforces them; an optional dependency may be skipped, but never installed
  outside its range.
* ``engines.node`` is tier **B**, not A. npm only *warns* on a mismatch unless
  ``engine-strict`` is set, and 02 decided the server is never told the caller's npm
  configuration. Calling it a gate would let the server assert an install failure it
  cannot know about, so it is parsed as the publisher's stated support range instead.

npm has no yank concept, so ``yanked`` is always ``None``. Unpublishing removes the
version rather than marking it, which is why it maps to absence and not to a notice.
What npm does have is ``deprecated``: the release still installs, and npm prints the
publisher's message. That is the npm counterpart of a yank notice, so it is carried as
:class:`~dependency_compat_mcp.domain.claims.DeprecatedInfo` rather than dropped.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, assert_never

from dependency_compat_mcp.adapters.protocol import (
    AliasedDependency,
    BundledDependency,
    DevDependency,
    LookupFailed,
    PlatformRestriction,
    ReleaseDocument,
    ReleaseLookup,
    ReleaseNotFound,
    UnrangedOptionalPeer,
)
from dependency_compat_mcp.domain import versions
from dependency_compat_mcp.domain.claims import (
    Claim,
    CompatibilityStatement,
    DeprecatedInfo,
    Evidence,
    EvidenceId,
    Fetched,
    InstallationGate,
    NarrativeEvidence,
    SourceId,
    VersionConstraintEvidence,
)
from dependency_compat_mcp.domain.errors import InputError
from dependency_compat_mcp.domain.targets import (
    CanonicalName,
    Namespace,
    NpmTarget,
    Target,
    TargetId,
    parse_npm_name,
    parse_semver_version,
)
from dependency_compat_mcp.infra.http import (
    HttpFailed,
    HttpNotFound,
    HttpOk,
    JsonFetcher,
    build_url,
)

__all__ = [
    "NPM_REGISTRY_HOST",
    "NpmAdapter",
    "PublishTimes",
    "PublishTimesFailed",
    "PublishTimesLookup",
    "parse_publish_times",
]

NPM_REGISTRY_HOST: Final = "registry.npmjs.org"

_NODE_RUNTIME: Final = TargetId(namespace="runtime", name=CanonicalName("node"))

# Dependency sections that describe a registry package, in the order they are parsed.
_DEPENDENCY_SECTIONS: Final[tuple[str, ...]] = (
    "dependencies",
    "optionalDependencies",
    "peerDependencies",
)

# Specifier prefixes that name something other than a registry range. node-semver rejects
# most of them anyway, but naming them documents the intent: this adapter only reasons
# about versions that come from the same registry it just read.
_NON_REGISTRY_PREFIXES: Final[tuple[str, ...]] = (
    "file:",
    "link:",
    "portal:",
    "workspace:",
    "npm:",
    "git:",
    "git+",
    "github:",
    "gitlab:",
    "bitbucket:",
    "http:",
    "https:",
)


class NpmAdapter:
    """Fetches and parses one exact-version npm manifest."""

    namespace: Namespace = "npm"
    source_id: SourceId = "npm_registry"

    __slots__ = ("_fetcher",)

    def __init__(self, fetcher: JsonFetcher) -> None:
        self._fetcher = fetcher

    publish_time_source_id: SourceId = "npm_publish_time"
    latest_source_id: SourceId = "npm_latest"

    async def fetch_publish_times(self, name: CanonicalName) -> PublishTimesLookup:
        """Read the publication instant of every version of ``name`` from its packument.

        A 404 is a failure here, not an absence: this lookup is only made for a release
        whose exact-version document was just read, so a missing packument says nothing
        about the release and everything about the attempt.
        """
        result = await self._fetcher.get_json(packument_url(name), keep=PACKUMENT_KEYS)
        match result:
            case HttpNotFound():
                return PublishTimesFailed(detail="not_found")
            case HttpFailed(detail=detail):
                return PublishTimesFailed(detail=detail)
            case HttpOk(payload=payload):
                return parse_publish_times(name, payload)
            case _:  # pragma: no cover - exhaustive over HttpResult
                assert_never(result)

    async def fetch_release(self, target: Target) -> ReleaseLookup:
        """Look up ``target`` and return a fully parsed document or a failure value."""
        if not isinstance(target, NpmTarget):
            return LookupFailed(target=target, detail="unsupported_namespace")

        result = await self._fetcher.get_json(release_url(target))
        match result:
            case HttpNotFound():
                return ReleaseNotFound(target=target)
            case HttpFailed(detail=detail):
                return LookupFailed(target=target, detail=detail)
            case HttpOk(payload=payload, retrieved_at=retrieved_at):
                return parse_manifest(target, payload, retrieved_at=retrieved_at)
            case _:  # pragma: no cover - exhaustive over HttpResult
                assert_never(result)


def release_url(target: NpmTarget) -> str:
    """The exact-version endpoint; a scoped name stays one encoded path segment."""
    return build_url(NPM_REGISTRY_HOST, str(target.name), str(target.version))


PACKUMENT_KEYS: Final = frozenset({"name", "time", "dist-tags"})
"""The packument keys this server reads. Everything else is skipped unparsed, which is
what lets the large packuments of popular packages (vite's is 37 MiB) be read at all."""


def packument_url(name: CanonicalName) -> str:
    """The full packument; read only for its ``time`` map."""
    return build_url(NPM_REGISTRY_HOST, str(name))


@dataclass(frozen=True, slots=True)
class PublishTimes:
    """Publication instants by exact version string, as the packument's ``time`` map has them.

    Only versions are kept: the map's ``created`` and ``modified`` keys describe the
    package, not a release, and an entry that does not parse is dropped rather than guessed.
    """

    by_version: Mapping[str, datetime]
    # The packument's `dist-tags.latest`, the release `npm install <name>` picks. None
    # when the document names none, which is not a failure of the time map beside it.
    latest: str | None = None

    def at(self, version: str) -> datetime | None:
        return self.by_version.get(version)


@dataclass(frozen=True, slots=True)
class PublishTimesFailed:
    detail: str


type PublishTimesLookup = PublishTimes | PublishTimesFailed


def parse_publish_times(name: CanonicalName, payload: object) -> PublishTimesLookup:
    """Parse a packument's ``time`` map. Pure.

    The document must name the package that was asked for, for the same reason an
    exact-version manifest must: a successful response must never lend another package's
    dates to this one.
    """
    if not isinstance(payload, dict):
        return PublishTimesFailed(detail="invalid_document")
    raw_name = payload.get("name")
    if not isinstance(raw_name, str):
        return PublishTimesFailed(detail="invalid_document")
    try:
        if parse_npm_name(raw_name) != name:
            return PublishTimesFailed(detail="invalid_document")
    except InputError:
        return PublishTimesFailed(detail="invalid_document")
    times = payload.get("time")
    if not isinstance(times, dict):
        return PublishTimesFailed(detail="invalid_document")
    by_version: dict[str, datetime] = {}
    for key, raw in times.items():
        if not isinstance(key, str) or key in ("created", "modified"):
            continue
        moment = _parse_timestamp(raw)
        if moment is not None:
            by_version[key] = moment
    return PublishTimes(by_version=by_version, latest=_latest_tag(payload))


def _latest_tag(payload: Mapping[str, object]) -> str | None:
    tags = payload.get("dist-tags")
    if not isinstance(tags, dict):
        return None
    latest = tags.get("latest")
    return latest if isinstance(latest, str) and latest else None


def _parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    # The registry writes UTC with a `Z`; a naive value is pinned to UTC rather than left
    # incomparable with the aware runtime release table.
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def package_page_url(target: NpmTarget) -> str:
    """The human-readable page used as ``evidence.url``.

    ``www.npmjs.com`` is intentionally **not** in ``ALLOWED_HOSTS``: this URL is only ever
    displayed to the caller, never fetched, so it needs no connection permission.
    """
    return f"https://www.npmjs.com/package/{target.name}/v/{target.version}"


def parse_manifest(
    target: NpmTarget, payload: object, *, retrieved_at: datetime
) -> ReleaseLookup:
    """Parse one exact-version manifest into claims and evidence. Pure."""
    if not isinstance(payload, dict):
        return LookupFailed(target=target, detail="invalid_document")

    raw_name = payload.get("name")
    raw_version = payload.get("version")
    if not isinstance(raw_name, str) or not isinstance(raw_version, str):
        return LookupFailed(target=target, detail="invalid_document")
    try:
        manifest_name = parse_npm_name(raw_name)
        manifest_version = parse_semver_version(raw_version)
    except InputError:
        return LookupFailed(target=target, detail="invalid_document")
    if manifest_name != target.name or manifest_version != target.version:
        # Defence in depth: a successful endpoint response must never substitute a nearby
        # or differently named release for the exact target the caller requested.
        return LookupFailed(target=target, detail="invalid_document")

    claims: list[Claim] = []
    evidence: list[Evidence] = []
    context = _Context(
        target=target,
        title=f"Package manifest for {target.name} {target.version}",
        url=package_page_url(target),
        provenance=Fetched(retrieved_at=retrieved_at),
    )

    _add_engines_node(payload, context, claims, evidence)
    for section in _DEPENDENCY_SECTIONS:
        _add_dependencies(payload, section, context, claims, evidence)

    return ReleaseDocument(
        target=target,
        released_at=None,
        # npm has no yank: a withdrawn version is unpublished, which is absence.
        yanked=None,
        claims=tuple(claims),
        evidence=tuple(evidence),
        deprecated=_deprecated_info(payload),
        aliases=_aliases(payload, context),
        unranged_optional_peers=_unranged_optional_peers(payload, context),
        bundled=_bundled(payload, context),
        dev_dependencies=_dev_dependencies(payload, context),
        platform=_platform(payload, context),
        declares_nothing=_declares_nothing(payload),
    )


def _declares_nothing(manifest: Mapping[str, object]) -> bool:
    """No entry in any dependency section and no ``engines.node``, read from the fields."""
    if any(manifest.get(section) for section in _DEPENDENCY_SECTIONS):
        return False
    engines = manifest.get("engines")
    return not (isinstance(engines, dict) and "node" in engines)


def _deprecated_info(manifest: Mapping[str, object]) -> DeprecatedInfo | None:
    """The publisher's deprecation message, if this release carries one.

    ``npm deprecate <pkg>@<version> ""`` lifts a deprecation by writing an empty string,
    so only a non-blank message counts.
    """
    message = manifest.get("deprecated")
    if not isinstance(message, str) or not message.strip():
        return None
    return DeprecatedInfo(message=message)


@dataclass(frozen=True, slots=True)
class _Context:
    """The per-document constants every evidence item shares."""

    target: NpmTarget
    title: str
    url: str
    provenance: Fetched


def _add_engines_node(
    manifest: Mapping[str, object],
    context: _Context,
    claims: list[Claim],
    evidence: list[Evidence],
) -> None:
    engines = manifest.get("engines")
    if not isinstance(engines, dict):
        return
    raw = engines.get("node")
    if not isinstance(raw, str) or not raw.strip():
        return

    identifier: EvidenceId = "npm:engines.node"
    claims.append(
        CompatibilityStatement(
            declared_about=_NODE_RUNTIME,
            # `engines` only ever states what the publisher supports; npm has no field for
            # an exclusion, so the stance is fixed rather than derived.
            stance="supports",
            expression=raw,
            scheme="semver",
            evidence_id=identifier,
        )
    )
    evidence.append(
        VersionConstraintEvidence(
            id=identifier,
            tier="B",
            source_type="registry_metadata",
            title=context.title,
            url=context.url,
            substantiates=(
                f"{context.target.name} {context.target.version} declares "
                f'engines.node "{raw}".'
            ),
            expression=raw,
            scheme="semver",
            provenance=context.provenance,
            declared_in="engines.node",
        )
    )


def _add_dependencies(
    manifest: Mapping[str, object],
    section: str,
    context: _Context,
    claims: list[Claim],
    evidence: list[Evidence],
) -> None:
    entries = manifest.get(section)
    if not isinstance(entries, dict):
        return
    optional = (
        _optional_peers(manifest) if section == "peerDependencies" else frozenset()
    )
    # npm lets an `optionalDependencies` entry override one of the same name in
    # `dependencies`, so that name is read once, from the optional section.
    overridden = (
        frozenset(_section_names(manifest, "optionalDependencies"))
        if section == "dependencies"
        else frozenset()
    )
    # Sorted so the output does not depend on the registry's key order.
    for raw_name in sorted(key for key in entries if isinstance(key, str)):
        raw_range = entries[raw_name]
        if not isinstance(raw_range, str) or raw_name in overridden:
            continue
        spec = raw_range
        try:
            dependency = parse_npm_name(raw_name)
        except InputError:
            continue
        aliased = _parse_alias(spec)
        if aliased is not None and aliased[0] == dependency:
            # `"string-width": "npm:string-width@^4.2.0"` names the package it installs
            # under its own name, so it gates that name like a plain range would.
            raw_range = aliased[1]
        elif raw_range.strip().startswith(_ALIAS_PREFIX):
            # Another package under this name: reported by `_aliases`, never a gate on
            # the alias name, which is not the package that gets installed.
            continue
        # Git, tarball and file specifiers, GitHub shorthands and dist-tags (`latest`)
        # still declare the dependency; they just name no range, so they become a gate
        # that decides nothing rather than disappearing into "no relationship".
        not_a_range = _is_non_registry_specifier(
            raw_range
        ) or not versions.valid_expression(raw_range, "semver")

        identifier: EvidenceId = f"npm:{section}:{dependency}"
        optional_peer = raw_name in optional
        claims.append(
            InstallationGate(
                declared_about=TargetId(namespace="npm", name=dependency),
                expression=raw_range,
                scheme="semver",
                bounded_above=versions.bounded_above(raw_range, "semver") is True,
                lower_bound=versions.lower_bound(raw_range, "semver"),
                # npm dependency ranges carry no environment condition. An optional peer
                # is still checked against a copy that is installed, so it stays a gate.
                condition=None,
                evidence_id=identifier,
                optional_peer=optional_peer,
                optional_dependency=section == "optionalDependencies",
                peer=section == "peerDependencies",
                not_a_range=not_a_range,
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
                    f'{section}["{dependency}"] = "{spec}"'
                    + (
                        ", marked optional in peerDependenciesMeta."
                        if optional_peer
                        else "."
                    )
                ),
                expression=raw_range,
                scheme="semver",
                provenance=context.provenance,
                declared_in=section,
            )
        )


_ALIAS_PREFIX: Final = "npm:"


def _aliases(
    manifest: Mapping[str, object], context: _Context
) -> tuple[AliasedDependency, ...]:
    """``dependencies`` entries that install a registry package under another name.

    ``"string-width-cjs": "npm:string-width@^4.2.0"`` puts string-width 4.x in
    ``node_modules/string-width-cjs``. Only ``dependencies`` is read: npm resolves an alias
    there, while a peer is satisfied by whatever the consumer installs under that name.
    """
    entries = manifest.get("dependencies")
    if not isinstance(entries, dict):
        return ()
    aliases: list[AliasedDependency] = []
    for alias in sorted(key for key in entries if isinstance(key, str)):
        spec = entries[alias]
        if not isinstance(spec, str):
            continue
        parsed = _parse_alias(spec)
        if parsed is None:
            continue
        package, expression = parsed
        try:
            same_name = parse_npm_name(alias) == package
        except InputError:
            same_name = False
        if same_name or not versions.valid_expression(expression, "semver"):
            # A same-name alias is read as an ordinary gate by `_add_dependencies`.
            continue
        identifier: EvidenceId = f"npm:dependencies:{alias}"
        aliases.append(
            AliasedDependency(
                alias=alias,
                package=package,
                expression=expression,
                evidence=VersionConstraintEvidence(
                    id=identifier,
                    tier="A",
                    source_type="registry_metadata",
                    title=context.title,
                    url=context.url,
                    substantiates=(
                        f"{context.target.name} {context.target.version} declares "
                        f'dependencies["{alias}"] = "{spec}", installing {package} '
                        f'"{expression}" under the name {alias}.'
                    ),
                    expression=expression,
                    scheme="semver",
                    provenance=context.provenance,
                    declared_in="dependencies",
                ),
            )
        )
    return tuple(aliases)


def _bundled(
    manifest: Mapping[str, object], context: _Context
) -> tuple[BundledDependency, ...]:
    """Dependencies the release ships in its tarball (``bundleDependencies``).

    npm accepts the field under either spelling, as a list of names or as ``true`` for
    every entry of ``dependencies``. A listed name only counts when ``dependencies`` or
    ``optionalDependencies`` declares it too, since that is the copy npm packs. A name whose
    specifier is an alias for another package (``"semver": "npm:chalk@^5"``) packs that
    other package under the name, so it is left out: it is not a copy of ``semver``.
    """
    raw = manifest.get("bundleDependencies")
    if raw is None:
        raw = manifest.get("bundledDependencies")
    declared = {
        *_section_names(manifest, "dependencies"),
        *_section_names(manifest, "optionalDependencies"),
    }
    if raw is True:
        names = sorted(_section_names(manifest, "dependencies"))
        how = "sets bundleDependencies to true, bundling every dependency"
    elif isinstance(raw, list):
        names = sorted({n for n in raw if isinstance(n, str) and n in declared})
        how = ""
    else:
        return ()
    found: list[BundledDependency] = []
    for raw_name in names:
        try:
            package = parse_npm_name(raw_name)
        except InputError:
            continue
        if not _installs_own_name(manifest, raw_name, package):
            continue
        found.append(
            BundledDependency(
                package=package,
                evidence=NarrativeEvidence(
                    id=f"npm:bundleDependencies:{package}",
                    tier="A",
                    source_type="registry_metadata",
                    title=context.title,
                    url=context.url,
                    substantiates=(
                        f"{context.target.name} {context.target.version} "
                        + (how or f'lists "{raw_name}" in bundleDependencies')
                        + "."
                    ),
                    provenance=context.provenance,
                ),
            )
        )
    return tuple(found)


def _dev_dependencies(
    manifest: Mapping[str, object], context: _Context
) -> tuple[DevDependency, ...]:
    """``devDependencies`` entries, kept apart from the claims.

    npm installs them only for the package's own development, so they constrain nothing a
    dependent project installs. An entry that installs another package under its key
    (``"x": "npm:y@^1"``) is left out, as it is no statement about a package named ``x``.
    """
    entries = manifest.get("devDependencies")
    if not isinstance(entries, dict):
        return ()
    found: list[DevDependency] = []
    for raw_name in sorted(name for name in entries if isinstance(name, str)):
        expression = entries[raw_name]
        if not isinstance(expression, str):
            continue
        try:
            package = parse_npm_name(raw_name)
        except InputError:
            continue
        if expression.strip().startswith(_ALIAS_PREFIX):
            aliased = _parse_alias(expression.strip())
            if aliased is None or aliased[0] != package:
                continue
            expression = aliased[1]
        found.append(
            DevDependency(
                package=package,
                expression=expression,
                evidence=NarrativeEvidence(
                    id=f"npm:devDependencies:{package}",
                    tier="A",
                    source_type="registry_metadata",
                    title=context.title,
                    url=context.url,
                    substantiates=(
                        f"{context.target.name} {context.target.version} lists "
                        f'"{raw_name}" in devDependencies as "{expression}".'
                    ),
                    provenance=context.provenance,
                ),
            )
        )
    return tuple(found)


# A platform entry is one of npm's platform names (`darwin`, `x64`, `musl`), optionally
# negated. Anything else is not an entry npm could match, and keeping it out means only such
# tokens reach a summary.
_PLATFORM_ENTRY: Final = re.compile(r"!?[a-z0-9_]{1,32}")


def _platform(
    manifest: Mapping[str, object], context: _Context
) -> PlatformRestriction | None:
    """The ``os``, ``cpu`` and ``libc`` fields, when any of them restricts installation.

    npm reads each as a list, accepts a lone string as a one-entry list, and treats a list
    whose only entry is ``any`` as no restriction (``npm-install-checks``). Entries that are
    not platform names are dropped, and an ``os`` or ``cpu`` field left empty restricts
    nothing. A ``libc`` field always restricts to Linux, so it is kept as ``any`` then.
    """
    fields = {
        key: _platform_entries(manifest.get(key)) for key in ("os", "cpu", "libc")
    }
    raw_libc = manifest.get("libc")
    if not fields["libc"] and (
        isinstance(raw_libc, list) or (isinstance(raw_libc, str) and raw_libc)
    ):
        # Unlike `os` and `cpu`, any `libc` field fails where npm detects no C library,
        # which is everywhere but Linux - `["any"]` included (`checkPlatform`).
        fields["libc"] = ("any",)
    if not any(fields.values()):
        return None
    listed = "; ".join(
        f"{key} {', '.join(values)}" for key, values in fields.items() if values
    )
    return PlatformRestriction(
        os=fields["os"],
        cpu=fields["cpu"],
        libc=fields["libc"],
        evidence=NarrativeEvidence(
            id="npm:platform",
            tier="A",
            source_type="registry_metadata",
            title=context.title,
            url=context.url,
            substantiates=(
                f"{context.target.name} {context.target.version} limits the platforms "
                f"it installs on: {listed}."
            ),
            provenance=context.provenance,
        ),
    )


def _platform_entries(raw: object) -> tuple[str, ...]:
    values = [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list):
        return ()
    entries = tuple(
        value
        for value in values
        if isinstance(value, str) and _PLATFORM_ENTRY.fullmatch(value)
    )
    if entries == ("any",):
        return ()
    return entries


def _installs_own_name(
    manifest: Mapping[str, object], raw_name: str, package: CanonicalName
) -> bool:
    """Does the entry npm reads for ``raw_name`` install the package of that name?

    ``optionalDependencies`` overrides ``dependencies`` for the same key, as in
    ``_add_dependencies``; an alias to a different package installs that package instead.
    """
    for section in ("optionalDependencies", "dependencies"):
        entries = manifest.get(section)
        if isinstance(entries, dict) and isinstance(entries.get(raw_name), str):
            aliased = _parse_alias(entries[raw_name])
            if aliased is not None:
                return aliased[0] == package
            return not entries[raw_name].strip().startswith(_ALIAS_PREFIX)
    return False


def _unranged_optional_peers(
    manifest: Mapping[str, object], context: _Context
) -> tuple[UnrangedOptionalPeer, ...]:
    """Optional peers that ``peerDependenciesMeta`` names and ``peerDependencies`` omits.

    npm reads peer edges from ``peerDependencies`` only, so such a name constrains nothing;
    it is kept apart from the claims and reported, never evaluated.
    """
    peers = manifest.get("peerDependencies")
    ranged = frozenset(
        name
        for name in (peers if isinstance(peers, dict) else {})
        if isinstance(name, str)
    )
    found: list[UnrangedOptionalPeer] = []
    for raw_name in sorted(_optional_peers(manifest) - ranged):
        try:
            package = parse_npm_name(raw_name)
        except InputError:
            continue
        found.append(
            UnrangedOptionalPeer(
                package=package,
                evidence=NarrativeEvidence(
                    id=f"npm:peerDependenciesMeta:{package}",
                    tier="A",
                    source_type="registry_metadata",
                    title=context.title,
                    url=context.url,
                    substantiates=(
                        f"{context.target.name} {context.target.version} marks "
                        f'"{raw_name}" optional in peerDependenciesMeta and gives it no '
                        "range in peerDependencies."
                    ),
                    provenance=context.provenance,
                ),
            )
        )
    return tuple(found)


def _parse_alias(spec: str) -> tuple[CanonicalName, str] | None:
    """``npm:<name>@<range>`` as ``(name, range)``; ``*`` when no range is given."""
    if not spec.startswith(_ALIAS_PREFIX):
        return None
    body = spec[len(_ALIAS_PREFIX) :]
    # A scoped name starts with `@`, so the range separator is the next `@`.
    separator = body.find("@", 1)
    raw_package, expression = (
        (body[:separator], body[separator + 1 :]) if separator > 0 else (body, "")
    )
    try:
        return parse_npm_name(raw_package), expression or "*"
    except InputError:
        return None


def _section_names(manifest: Mapping[str, object], section: str) -> list[str]:
    entries = manifest.get(section)
    if not isinstance(entries, dict):
        return []
    return [name for name in entries if isinstance(name, str)]


def _optional_peers(manifest: Mapping[str, object]) -> frozenset[str]:
    """Peer names whose ``peerDependenciesMeta`` entry sets ``optional`` to ``true``.

    Only a literal ``true`` counts, the value npm itself acts on; anything else leaves the
    peer an ordinary one.
    """
    meta = manifest.get("peerDependenciesMeta")
    if not isinstance(meta, dict):
        return frozenset()
    return frozenset(
        name
        for name, entry in meta.items()
        if isinstance(name, str)
        and isinstance(entry, dict)
        and entry.get("optional") is True
    )


def _is_non_registry_specifier(raw_range: str) -> bool:
    """Is this specifier something other than a registry version range?"""
    candidate = raw_range.strip()
    if candidate.startswith(_NON_REGISTRY_PREFIXES):
        return True
    # `user/repo` is GitHub shorthand; no SemVer range contains a slash.
    return "/" in candidate
