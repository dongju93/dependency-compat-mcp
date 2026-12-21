"""Fixture tests for the npm adapter.

Two decisions from 03 carry most of the weight here and are pinned by name:

* ``engines.node`` is tier **B**, not a tier-A gate, because npm only warns unless
  ``engine-strict`` is set and the server is never told the caller's npm configuration.
* The exact-version endpoint is requested directly. A nearby release is never substituted,
  and a 404 - including an unpublished release - is absence.

No test touches the network: the adapter is given a fake :class:`JsonFetcher`.
"""

import asyncio
import json
from collections.abc import Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dependency_compat_mcp.adapters.npm import (
    NpmAdapter,
    PublishTimes,
    PublishTimesFailed,
    parse_manifest,
    parse_publish_times,
)
from dependency_compat_mcp.adapters.protocol import (
    LookupFailed,
    ReleaseDocument,
    ReleaseNotFound,
    evidence_index,
    select_claims,
)
from dependency_compat_mcp.domain.claims import (
    CompatibilityStatement,
    DeprecatedInfo,
    Fetched,
    InstallationGate,
    VersionConstraintEvidence,
    claim_evidence_id,
)
from dependency_compat_mcp.domain.targets import (
    CanonicalName,
    NpmTarget,
    TargetId,
    parse_target,
)
from dependency_compat_mcp.infra.http import (
    HttpFailed,
    HttpNotFound,
    HttpOk,
    HttpResult,
)

FIXTURES = Path(__file__).parent / "fixtures" / "registry"
RETRIEVED_AT = datetime(2026, 8, 12, 9, 30, tzinfo=UTC)
NODE = TargetId(namespace="runtime", name=CanonicalName("node"))
SAMPLE_URL = "https://registry.npmjs.org/sample-package/4.19.2"
SAMPLE_PAGE = "https://www.npmjs.com/package/sample-package/v/4.19.2"


def run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Drive one coroutine to completion without an async pytest plugin."""
    return asyncio.run(coroutine)


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def npm_target(name: str = "sample-package", version: str = "4.19.2") -> NpmTarget:
    target = parse_target("npm", name, version)
    assert isinstance(target, NpmTarget)
    return target


class FakeFetcher:
    """A :class:`JsonFetcher` that answers from memory and records what was asked for."""

    def __init__(self, result: HttpResult) -> None:
        self.result = result
        self.requested: list[str] = []
        self.kept: list[frozenset[str] | None] = []

    async def get_json(
        self, url: str, *, keep: frozenset[str] | None = None
    ) -> HttpResult:
        self.requested.append(url)
        self.kept.append(keep)
        return self.result


def ok(payload: object, url: str = SAMPLE_URL) -> FakeFetcher:
    return FakeFetcher(HttpOk(url=url, payload=payload, retrieved_at=RETRIEVED_AT))


def fetch(fetcher: FakeFetcher, target: NpmTarget) -> Any:
    return run(NpmAdapter(fetcher).fetch_release(target))


def sample_document(target: NpmTarget | None = None) -> ReleaseDocument:
    selected = target or npm_target()
    payload = load("npm_sample_package.json")["versions"][str(selected.version)]
    document = parse_manifest(selected, payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    return document


def facts(document: ReleaseDocument) -> tuple[Any, ...]:
    """Everything a document parsed *except* its target.

    ``nodesemver.SemVer`` compares by identity, so two separately parsed ``NpmTarget``
    values are never equal even when they name the same release. Determinism is therefore
    asserted over the parsed content, which contains no ``SemVer``; comparisons that do
    involve a target reuse one instance instead.
    """
    return (document.claims, document.evidence, document.released_at, document.yanked)


# --------------------------------------------------------------------------------------
# Request shape
# --------------------------------------------------------------------------------------


def test_the_exact_version_endpoint_is_requested() -> None:
    fetcher = ok(load("npm_sample_package.json")["versions"]["4.19.2"])
    fetch(fetcher, npm_target())
    assert fetcher.requested == [SAMPLE_URL]


def test_a_scoped_name_is_encoded_as_one_path_segment() -> None:
    fetcher = ok(load("npm_scoped_package.json")["versions"]["3.1.0"])
    fetch(fetcher, npm_target("@example-scope/sample-helper", "3.1.0"))
    assert fetcher.requested == [
        "https://registry.npmjs.org/@example-scope%2Fsample-helper/3.1.0"
    ]


def test_the_adapter_advertises_its_namespace_and_source() -> None:
    adapter = NpmAdapter(ok({}))
    assert adapter.namespace == "npm"
    assert adapter.source_id == "npm_registry"


def test_a_target_from_another_namespace_is_refused_without_a_request() -> None:
    fetcher = ok({})
    result = run(
        NpmAdapter(fetcher).fetch_release(
            parse_target("pypi", "sample-project", "5.2.1")
        )
    )
    assert isinstance(result, LookupFailed)
    assert result.detail == "unsupported_namespace"
    assert fetcher.requested == []


# --------------------------------------------------------------------------------------
# Exact version selection
# --------------------------------------------------------------------------------------


def test_the_exact_version_manifest_is_read() -> None:
    older = sample_document(npm_target(version="4.18.0"))
    statement = one_statement(older)
    # 4.18.0's own engines range, not the newest version's.
    assert statement.expression == ">= 0.10.0"


def test_an_unpublished_version_404_is_absence() -> None:
    target = npm_target(version="4.19.3")
    assert fetch(FakeFetcher(HttpNotFound(url=SAMPLE_URL)), target) == ReleaseNotFound(
        target=target
    )


def test_a_different_manifest_is_an_invalid_document() -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    target = npm_target(version="5.0.0")
    assert fetch(ok(payload), target) == LookupFailed(
        target=target, detail="invalid_document"
    )


# --------------------------------------------------------------------------------------
# Claim normalisation
# --------------------------------------------------------------------------------------


def test_engines_node_is_a_tier_b_statement_not_an_installation_gate() -> None:
    """npm only warns on a mismatch unless ``engine-strict`` is set, and 02 keeps the
    caller's npm configuration out of the request, so the server must not claim an
    install failure it cannot know about."""
    document = sample_document()
    statement = one_statement(document)
    assert statement.declared_about == NODE
    assert statement.stance == "supports"
    assert statement.expression == ">= 18.17.0"
    assert statement.scheme == "semver"
    assert not any(
        isinstance(claim, InstallationGate) and claim.declared_about == NODE
        for claim in document.claims
    )


def test_engines_node_evidence_is_tier_b_registry_metadata() -> None:
    evidence = evidence_index(sample_document())["npm:engines.node"]
    assert isinstance(evidence, VersionConstraintEvidence)
    assert evidence.tier == "B"
    assert evidence.source_type == "registry_metadata"
    assert evidence.expression == ">= 18.17.0"
    assert evidence.scheme == "semver"
    assert evidence.provenance == Fetched(retrieved_at=RETRIEVED_AT)


def test_evidence_points_at_the_display_page_which_is_never_fetched() -> None:
    # www.npmjs.com is deliberately outside ALLOWED_HOSTS: it is shown, not requested.
    assert evidence_index(sample_document())["npm:engines.node"].url == SAMPLE_PAGE


def test_dependencies_become_tier_a_gates() -> None:
    gate = one_gate(sample_document(), "npm:dependencies:sample-util")
    assert gate.declared_about == TargetId("npm", CanonicalName("sample-util"))
    assert gate.expression == "^1.4.0"
    assert gate.scheme == "semver"
    assert gate.bounded_above is True
    assert gate.lower_bound is not None
    assert gate.lower_bound.release == (1, 4, 0)
    assert gate.condition is None


def test_peer_dependencies_become_gates_with_their_own_id_prefix() -> None:
    gate = one_gate(sample_document(), "npm:peerDependencies:sample-framework")
    assert gate.expression == "^7.0.0 || ^8.0.0"
    # A union of two closed branches is still closed above.
    assert gate.bounded_above is True


def test_an_optional_peer_stays_a_gate_and_says_it_is_optional() -> None:
    """npm skips installing it but still checks a copy that is installed."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["peerDependencies"] = {"sass": "^1.70.0", "less": "^4.0.0"}
    payload["peerDependenciesMeta"] = {
        "sass": {"optional": True},
        "less": {"optional": "yes"},
        "absent": {"optional": True},
    }
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    sass = one_gate(document, "npm:peerDependencies:sass")
    assert sass.optional_peer is True
    assert sass.expression == "^1.70.0"
    # Only a literal `true` makes a peer optional, as it does for npm.
    assert one_gate(document, "npm:peerDependencies:less").optional_peer is False
    # A meta entry with no range is not a gate.
    assert not any(
        claim_evidence_id(claim) == "npm:peerDependencies:absent"
        for claim in document.claims
    )
    (evidence,) = [e for e in document.evidence if e.id == "npm:peerDependencies:sass"]
    assert evidence.substantiates.endswith(", marked optional in peerDependenciesMeta.")


def test_an_optional_peer_without_a_range_is_kept_apart_from_the_gates() -> None:
    """typescript-eslint names typescript only in peerDependenciesMeta."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["peerDependencies"] = {"sass": "^1.70.0"}
    payload["peerDependenciesMeta"] = {
        "sass": {"optional": True},
        "typescript": {"optional": True},
        "less": {"optional": "yes"},
        "Not A Name": {"optional": True},
    }
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    (peer,) = document.unranged_optional_peers
    assert peer.package.value == "typescript"
    assert peer.evidence.id == "npm:peerDependenciesMeta:typescript"
    assert peer.evidence.substantiates.endswith(
        'marks "typescript" optional in peerDependenciesMeta and gives it no range in '
        "peerDependencies."
    )
    assert not any(
        claim_evidence_id(claim).endswith(":typescript") for claim in document.claims
    )
    assert peer.evidence not in document.evidence


def test_bundled_dependencies_are_read_under_either_spelling() -> None:
    """npm 10.9.0 bundles semver; a name not also in dependencies is not packed."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"semver": "^7.6.3", "chalk": "^5.3.0"}
    payload["optionalDependencies"] = {"fsevents": "^2.3.3"}
    payload["bundledDependencies"] = ["semver", "fsevents", "not-declared", 7]
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    assert [item.package.value for item in document.bundled] == ["fsevents", "semver"]
    semver = document.bundled[1].evidence
    assert semver.id == "npm:bundleDependencies:semver"
    assert semver.substantiates.endswith('lists "semver" in bundleDependencies.')


def test_dev_dependencies_are_kept_apart_from_the_claims() -> None:
    """devDependencies gate nothing a dependent installs, so they are no claims."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"ms": "^2.1.0"}
    payload["devDependencies"] = {
        "typescript": "^5.6.0",
        "mocha-cjs": "npm:mocha@^10.0.0",
        "debug": "npm:debug@^4.3.0",
        "chai": 5,
        "Bad Name": "^1.0.0",
    }
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    assert [
        (item.package.value, item.expression) for item in document.dev_dependencies
    ] == [
        ("debug", "^4.3.0"),
        ("typescript", "^5.6.0"),
    ]
    typescript = document.dev_dependencies[1].evidence
    assert typescript.id == "npm:devDependencies:typescript"
    assert typescript.substantiates.endswith(
        'lists "typescript" in devDependencies as "^5.6.0".'
    )
    assert not any(
        claim_evidence_id(claim).endswith(":typescript") for claim in document.claims
    )
    assert typescript not in document.evidence


def test_bundle_dependencies_true_bundles_every_dependency() -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"semver": "^7.6.3", "chalk": "^5.3.0"}
    payload["bundleDependencies"] = True
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    assert [item.package.value for item in document.bundled] == ["chalk", "semver"]
    assert document.bundled[0].evidence.substantiates.endswith(
        "sets bundleDependencies to true, bundling every dependency."
    )


def test_a_bundled_alias_is_not_a_copy_of_its_key() -> None:
    """`"semver": "npm:chalk@^5"` bundles chalk under the name semver."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {
        "semver": "npm:chalk@^5.0.0",
        "debug": "npm:debug@^4.3.0",
        "ms": "^2.1.0",
    }
    payload["optionalDependencies"] = {"ms": "npm:other@^1.0.0"}
    payload["bundleDependencies"] = ["semver", "debug", "ms"]
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    # A same-name alias installs debug itself; the optional override of ms does not.
    assert [item.package.value for item in document.bundled] == ["debug"]


@pytest.mark.parametrize("value", [False, "semver", {"semver": True}])
def test_a_malformed_bundle_field_bundles_nothing(value: object) -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"semver": "^7.6.3"}
    payload["bundleDependencies"] = value
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert document.bundled == ()


def test_a_dependency_is_never_an_optional_peer() -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"sass": "^1.70.0"}
    payload["peerDependenciesMeta"] = {"sass": {"optional": True}}
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert one_gate(document, "npm:dependencies:sass").optional_peer is False


def test_an_aliased_dependency_is_kept_apart_from_the_gates() -> None:
    """`"string-width-cjs": "npm:string-width@^4.2.0"` installs string-width 4.x."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {
        "string-width": "^5.1.2",
        "string-width-cjs": "npm:string-width@^4.2.0",
        "scoped-alias": "npm:@scope/pkg@~1.2.0",
        "unranged": "npm:left-pad",
        "tagged": "npm:left-pad@latest",
    }
    payload["peerDependencies"] = {"peer-alias": "npm:other@^1.0.0"}
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    assert [
        (alias.alias, str(alias.package), alias.expression)
        for alias in document.aliases
    ] == [
        ("scoped-alias", "@scope/pkg", "~1.2.0"),
        ("string-width-cjs", "string-width", "^4.2.0"),
        ("unranged", "left-pad", "*"),
    ]
    alias = document.aliases[1]
    assert alias.evidence.id == "npm:dependencies:string-width-cjs"
    assert alias.evidence.substantiates.endswith(
        'installing string-width "^4.2.0" under the name string-width-cjs.'
    )
    # The alias is no gate on either name, and its evidence is not in the catalogue.
    assert [
        claim_evidence_id(claim)
        for claim in document.claims
        if claim_evidence_id(claim).startswith("npm:dependencies:")
    ] == ["npm:dependencies:string-width"]
    assert all(e.id != alias.evidence.id for e in document.evidence)


def test_a_same_name_alias_is_an_ordinary_gate() -> None:
    """`"string-width": "npm:string-width@^4.2.0"` installs under the package's own name."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"string-width": "npm:string-width@^4.2.0"}
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    assert document.aliases == ()
    gate = one_gate(document, "npm:dependencies:string-width")
    assert gate.expression == "^4.2.0"
    (evidence,) = [
        e for e in document.evidence if e.id == "npm:dependencies:string-width"
    ]
    assert 'dependencies["string-width"] = "npm:string-width@^4.2.0"' in (
        evidence.substantiates
    )


def test_an_open_ended_range_is_recorded_as_unbounded_above() -> None:
    payload = load("npm_scoped_package.json")["versions"]["3.1.0"]
    document = parse_manifest(
        npm_target("@example-scope/sample-helper", "3.1.0"),
        payload,
        retrieved_at=RETRIEVED_AT,
    )
    assert isinstance(document, ReleaseDocument)
    gate = one_gate(document, "npm:peerDependencies:sample-package")
    assert gate.expression == ">=4.0.0"
    assert gate.bounded_above is False


def test_a_scoped_dependency_name_survives_intact() -> None:
    gate = one_gate(sample_document(), "npm:dependencies:@example-scope/sample-helper")
    assert gate.declared_about == TargetId(
        "npm", CanonicalName("@example-scope/sample-helper")
    )


def test_specifiers_that_do_not_name_a_registry_range_are_recorded_as_such() -> None:
    """A ``file:``, ``git+``, shorthand or dist-tag specifier still declares the
    dependency, so it is kept as a gate that names no range. An alias of another
    package, or a non-string value, is not a claim about this name at all."""
    gates = {
        claim.declared_about.name.value: claim
        for claim in sample_document().claims
        if isinstance(claim, InstallationGate)
    }
    assert set(gates) == {
        "sample-util",
        "@example-scope/sample-helper",
        "sample-framework",
        "vendored-fork",
        "patched-lib",
        "shorthand-lib",
        "tagged-lib",
    }
    unranged = {name for name, gate in gates.items() if gate.not_a_range}
    assert unranged == {"vendored-fork", "patched-lib", "shorthand-lib", "tagged-lib"}
    assert gates["patched-lib"].expression == (
        "git+https://example.invalid/patched-lib.git#v1.2.3"
    )
    assert not gates["patched-lib"].bounded_above
    assert gates["patched-lib"].lower_bound is None


def test_dev_dependencies_are_not_claims() -> None:
    # They are not installed for a consumer of the package.
    assert "npm:devDependencies:sample-test-runner" not in evidence_index(
        sample_document()
    )


def test_exact_version_manifests_have_no_release_time() -> None:
    assert sample_document().released_at is None


def test_npm_releases_are_never_yanked() -> None:
    assert sample_document().yanked is None


def test_a_deprecation_message_is_carried_verbatim() -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["deprecated"] = "Upgrade to 5.x; 4.x has a known vulnerability."
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert document.deprecated == DeprecatedInfo(
        message="Upgrade to 5.x; 4.x has a known vulnerability."
    )


@pytest.mark.parametrize("message", ["", "  ", None, True])
def test_a_lifted_or_malformed_deprecation_is_not_reported(message: object) -> None:
    """`npm deprecate pkg@1.0.0 ""` lifts a deprecation by writing an empty string."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["deprecated"] = message
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert document.deprecated is None


def test_a_manifest_without_engines_produces_no_statement() -> None:
    payload = load("npm_scoped_package.json")["versions"]["3.1.0"]
    document = parse_manifest(
        npm_target("@example-scope/sample-helper", "3.1.0"),
        payload,
        retrieved_at=RETRIEVED_AT,
    )
    assert isinstance(document, ReleaseDocument)
    assert not any(
        isinstance(claim, CompatibilityStatement) for claim in document.claims
    )


@pytest.mark.parametrize("node_range", ["", "   ", None, 18])
def test_an_engines_node_that_is_not_a_range_string_produces_no_statement(
    node_range: object,
) -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["engines"] = {"node": node_range}
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert not any(
        isinstance(claim, CompatibilityStatement) for claim in document.claims
    )


def test_a_legacy_capitalised_dependency_name_is_kept_as_written() -> None:
    """browserify depends on `JSONStream`; dropping it would hide a declared gate."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"JSONStream": "^1.0.3"}
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    gate = one_gate(document, "npm:dependencies:JSONStream")
    assert gate.declared_about == TargetId("npm", CanonicalName("JSONStream"))


def test_a_dependency_name_the_boundary_rejects_is_skipped() -> None:
    """An identity the tool boundary would refuse must not enter the domain through a
    dependency list."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = {"@Upper/scope": "^1.0.0", ".hidden": "^1.0.0"}
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert not any(
        claim_evidence_id(claim).startswith("npm:dependencies:")
        for claim in document.claims
    )


# --------------------------------------------------------------------------------------
# Determinism and referential integrity
# --------------------------------------------------------------------------------------


def test_parsing_the_same_fixture_twice_is_identical() -> None:
    """03 "결정성": the same inputs must produce the same values, byte for byte."""
    assert facts(sample_document()) == facts(sample_document())


def test_claim_order_does_not_depend_on_the_registry_key_order() -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["dependencies"] = dict(reversed(list(payload["dependencies"].items())))
    reordered = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(reordered, ReleaseDocument)
    assert facts(reordered) == facts(sample_document())


def test_every_claim_resolves_to_evidence_in_the_same_document() -> None:
    document = sample_document()
    index = evidence_index(document)
    assert len(index) == len(document.evidence)  # ids are unique within the document
    for claim in document.claims:
        assert claim_evidence_id(claim) in index


def test_select_claims_filters_by_what_a_claim_is_about() -> None:
    document = sample_document()
    assert {claim_evidence_id(claim) for claim in select_claims(document, NODE)} == {
        "npm:engines.node"
    }


# --------------------------------------------------------------------------------------
# Failure and absence
# --------------------------------------------------------------------------------------


def test_a_404_is_absence() -> None:
    target = npm_target()
    assert fetch(FakeFetcher(HttpNotFound(url=SAMPLE_URL)), target) == ReleaseNotFound(
        target=target
    )


@pytest.mark.parametrize(
    "detail",
    [
        "timeout",
        "rate_limited",
        "response_too_large",
        "invalid_json",
        "transport_error",
    ],
)
def test_a_lookup_failure_keeps_its_code(detail: str) -> None:
    """A failed response must stay distinguishable from a package that does not exist."""
    target = npm_target()
    result = fetch(FakeFetcher(HttpFailed(url=SAMPLE_URL, detail=detail)), target)
    assert result == LookupFailed(target=target, detail=detail)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "a string",
        7,
        {},
        {"name": "sample-package"},
        {"name": "sample-package", "version": []},
    ],
)
def test_a_body_that_is_not_a_manifest_is_a_failure_not_an_empty_document(
    payload: object,
) -> None:
    target = npm_target()
    assert fetch(ok(payload), target) == LookupFailed(
        target=target, detail="invalid_document"
    )


def test_a_manifest_with_an_invalid_identity_is_a_failure() -> None:
    target = npm_target()
    assert fetch(ok({"name": "UPPERCASE", "version": "4.19.2"}), target) == (
        LookupFailed(target=target, detail="invalid_document")
    )


def test_missing_optional_fields_are_tolerated() -> None:
    result = fetch(ok({"name": "sample-package", "version": "4.19.2"}), npm_target())
    assert isinstance(result, ReleaseDocument)
    assert result.claims == ()
    assert result.released_at is None


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def one_gate(document: ReleaseDocument, evidence_id: str) -> InstallationGate:
    gates = [
        claim
        for claim in document.claims
        if isinstance(claim, InstallationGate) and claim.evidence_id == evidence_id
    ]
    assert len(gates) == 1, f"expected exactly one gate for {evidence_id}"
    return gates[0]


def one_statement(document: ReleaseDocument) -> CompatibilityStatement:
    statements = [
        claim for claim in document.claims if isinstance(claim, CompatibilityStatement)
    ]
    assert len(statements) == 1
    return statements[0]


# --------------------------------------------------------------------------------------
# Packument time map
# --------------------------------------------------------------------------------------

SCOPED = CanonicalName("@scope/pkg")


def test_publish_times_read_versions_and_skip_package_keys() -> None:
    parsed = parse_publish_times(
        SCOPED,
        {
            "name": "@scope/pkg",
            "time": {
                "created": "2020-01-01T00:00:00.000Z",
                "modified": "2026-01-01T00:00:00.000Z",
                "1.0.0": "2021-02-03T04:05:06.789Z",
                "1.1.0": "not a date",
                "1.2.0": 7,
            },
        },
    )

    assert parsed == PublishTimes(
        by_version={"1.0.0": datetime(2021, 2, 3, 4, 5, 6, 789000, tzinfo=UTC)}
    )
    assert isinstance(parsed, PublishTimes)
    assert parsed.at("1.1.0") is None


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([], id="not-an-object"),
        pytest.param({"time": {}}, id="no-name"),
        pytest.param({"name": "@scope/other", "time": {}}, id="other-package"),
        pytest.param({"name": "Not Valid", "time": {}}, id="invalid-name"),
        pytest.param({"name": "@scope/pkg"}, id="no-time"),
    ],
)
def test_publish_times_refuse_a_document_about_something_else(payload: object) -> None:
    assert parse_publish_times(SCOPED, payload) == PublishTimesFailed(
        detail="invalid_document"
    )


def test_publish_times_read_the_scoped_packument_url() -> None:
    fetcher = ok({"name": "@scope/pkg", "time": {}})
    run(NpmAdapter(fetcher).fetch_publish_times(SCOPED))

    assert fetcher.requested == ["https://registry.npmjs.org/@scope%2Fpkg"]
    # Read trimmed, so a packument larger than the plain ceiling still fits.
    assert fetcher.kept == [frozenset({"name", "time", "dist-tags"})]


def test_publish_times_carry_the_latest_dist_tag() -> None:
    parsed = parse_publish_times(
        SCOPED,
        {
            "name": "@scope/pkg",
            "dist-tags": {"latest": "1.0.0", "next": "2.0.0-rc.1"},
            "time": {"1.0.0": "2021-02-03T04:05:06.789Z"},
        },
    )

    assert isinstance(parsed, PublishTimes)
    assert parsed.latest == "1.0.0"


@pytest.mark.parametrize(
    "tags",
    [
        pytest.param(None, id="no-dist-tags"),
        pytest.param([], id="not-an-object"),
        pytest.param({"next": "2.0.0"}, id="no-latest"),
        pytest.param({"latest": ""}, id="empty"),
        pytest.param({"latest": 1}, id="not-a-string"),
    ],
)
def test_a_missing_latest_tag_leaves_the_time_map_usable(tags: object) -> None:
    payload: dict[str, object] = {
        "name": "@scope/pkg",
        "time": {"1.0.0": "2021-02-03T04:05:06.789Z"},
    }
    if tags is not None:
        payload["dist-tags"] = tags
    parsed = parse_publish_times(SCOPED, payload)

    assert isinstance(parsed, PublishTimes)
    assert parsed.latest is None
    assert parsed.at("1.0.0") is not None


def test_an_exact_version_document_is_read_whole() -> None:
    fetcher = ok(load("npm_sample_package.json")["versions"]["4.19.2"])
    fetch(fetcher, npm_target())

    assert fetcher.kept == [None]


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        (HttpNotFound(url=SAMPLE_URL), "not_found"),
        (HttpFailed(url=SAMPLE_URL, detail="timeout"), "timeout"),
    ],
)
def test_publish_times_report_a_failed_packument(
    result: HttpResult, detail: str
) -> None:
    lookup = run(NpmAdapter(FakeFetcher(result)).fetch_publish_times(SCOPED))

    assert lookup == PublishTimesFailed(detail=detail)


def test_platform_fields_are_read_as_npm_reads_them() -> None:
    """A lone string is one entry, ``any`` restricts nothing, a non-name is dropped."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["os"] = "linux"
    payload["cpu"] = ["x64", "!ia32", "x64; rm -rf /", 7]
    payload["libc"] = None
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)

    platform = document.platform
    assert platform is not None
    assert (platform.os, platform.cpu, platform.libc) == (
        ("linux",),
        ("x64", "!ia32"),
        (),
    )
    assert platform.render() == "os: linux; cpu: x64, !ia32"
    assert platform.evidence.id == "npm:platform"
    assert platform.evidence.substantiates.endswith(
        "limits the platforms it installs on: os linux; cpu x64, !ia32."
    )
    assert platform.evidence not in document.evidence


@pytest.mark.parametrize("value", [None, [], ["any"], {"os": "linux"}, [""], "Linux!"])
def test_a_field_that_restricts_nothing_gives_no_platform(value: object) -> None:
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["os"] = value
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert document.platform is None


@pytest.mark.parametrize("value", [["any"], [], "glibc!"])
def test_any_libc_field_still_needs_linux(value: object) -> None:
    """npm fails a libc field, even ``["any"]``, wherever it detects no libc."""
    payload = load("npm_sample_package.json")["versions"]["4.19.2"]
    payload["libc"] = value
    document = parse_manifest(npm_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert document.platform is not None
    assert document.platform.libc == ("any",)
    assert document.platform.render() == "libc: any"
