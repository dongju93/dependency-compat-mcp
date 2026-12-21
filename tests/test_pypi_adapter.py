"""Fixture tests for the PyPI adapter.

03 "테스트 전략" asks adapters to be tested against recorded response shapes plus the
abnormal cases: malformed JSON, missing fields, an oversized response and a rate limit.
Those four arrive as :class:`HttpFailed` values here, because :mod:`infra.http` has already
turned them into codes; what this file checks is that the adapter preserves the code
instead of collapsing every failure into one.

No test touches the network: the adapter is given a fake :class:`JsonFetcher`.
"""

import asyncio
import hashlib
import json
from collections.abc import Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dependency_compat_mcp.adapters.protocol import (
    CoreMetadata,
    CoreMetadataFailed,
    CoreMetadataRef,
    IndexFiles,
    IndexFilesFailed,
    LatestRelease,
    LatestReleaseFailed,
    LookupFailed,
    ProjectStatus,
    ProjectStatusFailed,
    ReleaseDocument,
    ReleaseNotFound,
    evidence_index,
    select_claims,
)
from dependency_compat_mcp.adapters.pypi import (
    PROJECT_KEYS,
    PyPIAdapter,
    parse_core_metadata,
    parse_index_files,
    parse_latest,
    parse_project_status,
    parse_release,
    with_core_metadata,
)
from dependency_compat_mcp.domain.claims import (
    Corroboration,
    Fetched,
    InstallationGate,
    NarrativeEvidence,
    VersionConstraintEvidence,
    claim_evidence_id,
)
from dependency_compat_mcp.domain.targets import (
    CanonicalName,
    PyPITarget,
    TargetId,
    parse_target,
)
from dependency_compat_mcp.domain.wheels import IndexFile, WheelTag
from dependency_compat_mcp.infra.http import (
    HttpBytesOk,
    HttpBytesResult,
    HttpFailed,
    HttpNotFound,
    HttpOk,
    HttpResult,
)

FIXTURES = Path(__file__).parent / "fixtures" / "registry"
RETRIEVED_AT = datetime(2026, 8, 12, 9, 30, tzinfo=UTC)
PYTHON = TargetId(namespace="runtime", name=CanonicalName("python"))
SAMPLE_URL = "https://pypi.org/pypi/sample-project/5.2.1/json"
SAMPLE_PAGE = "https://pypi.org/project/sample-project/5.2.1/"


def run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Drive one coroutine to completion without an async pytest plugin."""
    return asyncio.run(coroutine)


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def pypi_target(name: str = "sample-project", version: str = "5.2.1") -> PyPITarget:
    target = parse_target("pypi", name, version)
    assert isinstance(target, PyPITarget)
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


def fetch(fetcher: FakeFetcher, target: PyPITarget | None = None) -> Any:
    return run(PyPIAdapter(fetcher).fetch_release(target or pypi_target()))


def sample_document() -> ReleaseDocument:
    document = parse_release(
        pypi_target(), load("pypi_sample_project_5.2.1.json"), retrieved_at=RETRIEVED_AT
    )
    assert isinstance(document, ReleaseDocument)
    return document


# --------------------------------------------------------------------------------------
# Request shape
# --------------------------------------------------------------------------------------


def test_the_exact_release_endpoint_is_requested() -> None:
    fetcher = ok(load("pypi_sample_project_5.2.1.json"))
    fetch(fetcher)
    # The version is in the path, so PyPI - not the adapter - decides whether it exists.
    assert fetcher.requested == [SAMPLE_URL]


def test_the_adapter_advertises_its_namespace_and_source() -> None:
    adapter = PyPIAdapter(ok({}))
    assert adapter.namespace == "pypi"
    assert adapter.source_id == "pypi_json"


def test_a_target_from_another_namespace_is_refused_without_a_request() -> None:
    fetcher = ok({})
    result = run(
        PyPIAdapter(fetcher).fetch_release(parse_target("npm", "left-pad", "1.3.0"))
    )
    assert isinstance(result, LookupFailed)
    assert result.detail == "unsupported_namespace"
    assert fetcher.requested == []


# --------------------------------------------------------------------------------------
# Claim normalisation
# --------------------------------------------------------------------------------------


def test_requires_python_becomes_a_tier_a_gate_about_the_python_runtime() -> None:
    document = sample_document()
    gate = one_gate(document, "pypi:requires_python")
    assert gate.declared_about == PYTHON
    assert gate.expression == ">=3.10,<3.14"
    assert gate.scheme == "pep440"
    assert gate.bounded_above is True
    assert gate.lower_bound is not None
    assert gate.lower_bound.release == (3, 10)
    assert gate.condition is None


def test_requires_python_evidence_carries_the_expression_and_the_project_page() -> None:
    evidence = evidence_index(sample_document())["pypi:requires_python"]
    assert isinstance(evidence, VersionConstraintEvidence)
    assert evidence.tier == "A"
    assert evidence.source_type == "registry_metadata"
    assert evidence.title == "Distribution metadata for sample-project 5.2.1"
    # 04: a URL the caller can open, not the JSON document the server read.
    assert evidence.url == SAMPLE_PAGE
    assert evidence.expression == ">=3.10,<3.14"
    assert evidence.scheme == "pep440"
    assert evidence.provenance == Fetched(retrieved_at=RETRIEVED_AT)


def test_each_requires_dist_entry_becomes_a_gate_about_the_named_package() -> None:
    document = sample_document()
    gate = one_gate(document, "pypi:requires_dist:sample-client")
    assert gate.declared_about == TargetId("pypi", CanonicalName("sample-client"))
    assert gate.scheme == "pep440"
    assert gate.bounded_above is True


def test_a_requirement_name_is_canonicalised_before_it_becomes_an_identity() -> None:
    document = sample_document()
    # `Sample_Normalise` in the metadata; `sample-normalise` as a domain identity.
    gate = one_gate(document, "pypi:requires_dist:sample-normalise")
    assert gate.declared_about == TargetId("pypi", CanonicalName("sample-normalise"))


def test_an_empty_specifier_is_a_gate_that_admits_everything() -> None:
    """PEP 440: an empty specifier set matches every version, so it has no ceiling.

    Recording it as a gate with an empty expression keeps it distinct from "no constraint
    was declared", which produces no claim at all.
    """
    gate = one_gate(sample_document(), "pypi:requires_dist:typed-extras")
    assert gate.expression == ""
    assert gate.bounded_above is False
    assert gate.lower_bound is None


def test_a_direct_reference_is_recorded_without_a_range() -> None:
    """Its empty specifier must not read as "every version"; the URL is kept instead."""
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["requires_dist"] = [
        "direct-dep @ https://example.invalid/direct-dep-1.0.whl ; python_version >= '3'"
    ]

    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    (claim,) = select_claims(document, TargetId("pypi", CanonicalName("direct-dep")))
    assert isinstance(claim, InstallationGate)
    assert claim.not_a_range
    assert claim.expression == "https://example.invalid/direct-dep-1.0.whl"
    assert claim.condition is not None
    assert not claim.bounded_above


def test_a_marker_is_preserved_as_a_condition_rather_than_assumed_true() -> None:
    document = sample_document()
    conditional = one_gate(document, "pypi:requires_dist:sample-client#2")
    assert conditional.condition is not None
    assert conditional.condition.expression == 'python_version < "3.11"'
    assert conditional.condition.decidability == "environment_dependent"

    guarded = one_gate(document, "pypi:requires_dist:sample-plugin")
    assert guarded.condition is not None
    assert guarded.condition.decidability == "extra_guarded"


def test_the_marker_survives_into_the_human_readable_evidence() -> None:
    evidence = evidence_index(sample_document())["pypi:requires_dist:sample-client#2"]
    assert 'python_version < "3.11"' in evidence.substantiates


def test_two_requirements_on_one_package_get_distinct_ids() -> None:
    document = sample_document()
    ids = [claim_evidence_id(claim) for claim in document.claims]
    assert ids.count("pypi:requires_dist:sample-client") == 1
    assert ids.count("pypi:requires_dist:sample-client#2") == 1


def test_an_unparseable_requirement_is_skipped_rather_than_guessed() -> None:
    # The fixture holds `"not a requirement!!"` and a bare integer.
    document = sample_document()
    names = {
        claim.declared_about.name.value
        for claim in document.claims
        if isinstance(claim, InstallationGate)
    }
    assert names == {
        "python",
        "sample-client",
        "typed-extras",
        "sample-normalise",
        "sample-plugin",
    }


def test_dotted_python_classifiers_become_one_tier_c_corroboration() -> None:
    document = sample_document()
    corroborations = [
        claim for claim in document.claims if isinstance(claim, Corroboration)
    ]
    assert len(corroborations) == 1
    assert corroborations[0].declared_about == PYTHON
    # `3` and `3 :: Only` say nothing about which 3.x releases were tested.
    assert corroborations[0].enumerated_versions == frozenset(
        {"3.10", "3.11", "3.12", "3.13"}
    )


def test_classifier_evidence_is_narrative_because_an_enumeration_is_not_a_range() -> (
    None
):
    evidence = evidence_index(sample_document())["pypi:classifiers"]
    assert isinstance(evidence, NarrativeEvidence)
    assert evidence.tier == "C"
    assert evidence.source_type == "registry_classifier"


def test_released_at_is_the_earliest_upload_of_the_release() -> None:
    # The sdist landed two minutes before the wheel; the release appeared with the first.
    assert sample_document().released_at == datetime(2026, 2, 2, 9, 58, tzinfo=UTC)


def test_a_healthy_release_is_not_marked_yanked() -> None:
    assert sample_document().yanked is None


# --------------------------------------------------------------------------------------
# Sparse and withdrawn releases
# --------------------------------------------------------------------------------------


def test_metadata_that_declares_nothing_produces_no_claims() -> None:
    """Absence is not evidence (03 absolute rule 2), so nothing is invented here."""
    document = parse_release(
        pypi_target("bare-metadata", "1.0"),
        load("pypi_bare_metadata_1.0.json"),
        retrieved_at=RETRIEVED_AT,
    )
    assert isinstance(document, ReleaseDocument)
    assert document.claims == ()
    assert document.evidence == ()
    assert document.released_at is None
    assert document.yanked is None


@pytest.mark.parametrize(
    ("requires_dist", "recorded"),
    [(None, False), ([], True), (["library>=1"], True), ("library>=1", False)],
)
def test_only_a_listed_requires_dist_counts_as_a_recorded_dependency_list(
    requires_dist: object, recorded: bool
) -> None:
    """`null` on PyPI is "not recorded" as often as "none", so it proves neither."""
    payload = load("pypi_bare_metadata_1.0.json")
    payload["info"]["requires_dist"] = requires_dist
    document = parse_release(
        pypi_target("bare-metadata", "1.0"), payload, retrieved_at=RETRIEVED_AT
    )
    assert isinstance(document, ReleaseDocument)
    assert document.dependencies_recorded is recorded


def test_a_yanked_release_is_still_parsed_and_carries_its_reason() -> None:
    document = parse_release(
        pypi_target("yanked-release", "2.0.0"),
        load("pypi_yanked_release_2.0.0.json"),
        retrieved_at=RETRIEVED_AT,
    )
    assert isinstance(document, ReleaseDocument)
    assert document.yanked is not None
    assert document.yanked.reason == "Broken wheel; use 2.0.1."
    # A distribution state, not a compatibility judgement: the claims are still there.
    assert one_gate(document, "pypi:requires_python").expression == ">=3.12"


def test_a_partially_yanked_release_is_not_treated_as_withdrawn() -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["urls"][0]["yanked"] = True
    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    # One installable file remains, so the release itself is not withdrawn.
    assert document.yanked is None


def test_a_requirement_name_the_boundary_rejects_is_skipped() -> None:
    """``packaging`` and 02's name grammar do not agree everywhere.

    Where they disagree the stricter one wins: an identity the tool boundary would refuse
    must not be able to enter the domain through a dependency list.
    """
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["requires_dist"] = ["a" * 300 + ">=1"]
    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert not any(
        claim.declared_about.namespace == "pypi" for claim in document.claims
    )


def test_a_third_requirement_on_one_package_continues_the_suffix() -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["requires_dist"] = ["dup>=1", "dup>=2", "dup>=3"]
    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    ids = [claim_evidence_id(claim) for claim in document.claims]
    assert [entry for entry in ids if entry.startswith("pypi:requires_dist:")] == [
        "pypi:requires_dist:dup",
        "pypi:requires_dist:dup#2",
        "pypi:requires_dist:dup#3",
    ]


@pytest.mark.parametrize("upload_time", ["not a timestamp", "", None, 20260202])
def test_an_unreadable_upload_time_does_not_break_the_release_date(
    upload_time: object,
) -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["urls"][1]["upload_time_iso_8601"] = upload_time
    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    # The remaining file still dates the release.
    assert document.released_at == datetime(2026, 2, 2, 10, 0, 0, 123456, tzinfo=UTC)


def test_a_release_whose_every_file_is_yanked_is_withdrawn() -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    for entry in payload["urls"]:
        entry["yanked"] = True
        entry["yanked_reason"] = None
    payload["urls"][1]["yanked_reason"] = "Superseded."
    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert document.yanked is not None
    assert document.yanked.reason == "Superseded."


def test_a_version_spelling_we_cannot_parse_is_an_invalid_document() -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["version"] = "release-five"
    assert fetch(ok(payload)) == LookupFailed(
        target=pypi_target(), detail="invalid_document"
    )


# --------------------------------------------------------------------------------------
# Determinism and referential integrity
# --------------------------------------------------------------------------------------


def test_parsing_the_same_fixture_twice_is_identical() -> None:
    """03 "결정성": the same inputs must produce the same values, byte for byte."""
    assert sample_document() == sample_document()


def test_every_claim_resolves_to_evidence_in_the_same_document() -> None:
    document = sample_document()
    index = evidence_index(document)
    assert len(index) == len(document.evidence)  # ids are unique within the document
    for claim in document.claims:
        assert claim_evidence_id(claim) in index


def test_select_claims_filters_by_what_a_claim_is_about() -> None:
    document = sample_document()
    about_python = select_claims(document, PYTHON)
    assert {claim_evidence_id(claim) for claim in about_python} == {
        "pypi:requires_python",
        "pypi:classifiers",
    }
    assert select_claims(document, TargetId("pypi", CanonicalName("absent"))) == ()


# --------------------------------------------------------------------------------------
# Failure and absence
# --------------------------------------------------------------------------------------


def test_a_404_is_absence() -> None:
    result = fetch(FakeFetcher(HttpNotFound(url=SAMPLE_URL)))
    assert result == ReleaseNotFound(target=pypi_target())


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
    """The code reaches ``SourceCheck.detail``, so it must not be flattened."""
    result = fetch(FakeFetcher(HttpFailed(url=SAMPLE_URL, detail=detail)))
    assert result == LookupFailed(target=pypi_target(), detail=detail)


@pytest.mark.parametrize(
    "payload", [None, [], "a string", 7, {}, {"info": None}, {"info": []}]
)
def test_a_body_that_is_not_a_release_document_is_a_failure_not_an_empty_document(
    payload: object,
) -> None:
    result = fetch(ok(payload))
    assert result == LookupFailed(target=pypi_target(), detail="invalid_document")


def test_missing_optional_fields_are_tolerated() -> None:
    result = fetch(ok({"info": {"name": "sample-project", "version": "5.2.1"}}))
    assert isinstance(result, ReleaseDocument)
    assert result.claims == ()


def test_a_document_for_another_release_is_never_substituted() -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["version"] = "5.2.2"
    assert fetch(ok(payload)) == LookupFailed(
        target=pypi_target(), detail="invalid_document"
    )


@pytest.mark.parametrize("field", ["name", "version"])
@pytest.mark.parametrize("value", [None, 7, True, [], {}, "", "not valid!", " spaced "])
def test_invalid_identity_fields_are_lookup_failures(field: str, value: object) -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"][field] = value
    assert fetch(ok(payload)) == LookupFailed(
        target=pypi_target(), detail="invalid_document"
    )


@pytest.mark.parametrize("field", ["name", "version"])
def test_missing_identity_fields_are_lookup_failures(field: str) -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    del payload["info"][field]
    assert fetch(ok(payload)) == LookupFailed(
        target=pypi_target(), detail="invalid_document"
    )


def test_a_document_for_another_project_is_an_invalid_document() -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["name"] = "another-project"
    assert fetch(ok(payload)) == LookupFailed(
        target=pypi_target(), detail="invalid_document"
    )


@pytest.mark.parametrize(
    "name", ["Sample_Project", "sample.project", "SAMPLE--Project"]
)
def test_equivalent_project_names_still_identify_this_release(name: str) -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["name"] = name
    assert isinstance(fetch(ok(payload)), ReleaseDocument)


@pytest.mark.parametrize("version", ["5.2.1.0", "v5.2.1", "V5.2.1", "5.2.1.0.0"])
def test_an_equivalent_version_spelling_is_still_this_release(version: str) -> None:
    """Registry metadata is held to PEP 440 equality, not to the caller's spelling rule.

    The tool boundary refuses ``v5.2.1`` because the server does not rewrite what a
    caller typed. PyPI is not a caller: it serves releases published under spellings
    PEP 440 accepts and normalises, and each of these names release 5.2.1.
    """
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["version"] = version
    assert isinstance(fetch(ok(payload)), ReleaseDocument)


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


# --------------------------------------------------------------------------------------
# latest release
# --------------------------------------------------------------------------------------

SAMPLE_NAME = CanonicalName("sample-project")


def test_the_latest_release_is_read_from_the_trimmed_project_document() -> None:
    fetcher = ok({"info": {"name": "Sample_Project", "version": "6.0"}})
    latest = run(PyPIAdapter(fetcher).fetch_latest(SAMPLE_NAME))

    assert latest == LatestRelease(version="6.0")
    assert fetcher.requested == ["https://pypi.org/pypi/sample-project/json"]
    assert fetcher.kept == [PROJECT_KEYS]
    assert frozenset({"info"}) == PROJECT_KEYS


@pytest.mark.parametrize(
    ("listed", "versions"),
    [
        pytest.param(["5.1", "5.1.15"], ("5.1", "5.1.15"), id="listed"),
        pytest.param(None, None, id="absent"),
        pytest.param("5.1", None, id="not-a-list"),
        pytest.param(["5.1", 5], None, id="not-strings"),
    ],
)
def test_the_simple_index_version_list_rides_along_with_the_status(
    listed: object, versions: tuple[str, ...] | None
) -> None:
    payload: dict[str, object] = {"project-status": {"status": "archived"}}
    if listed is not None:
        payload["versions"] = listed
    parsed = parse_project_status(payload, url=STATUS_URL, retrieved_at=RETRIEVED_AT)

    # A malformed list leaves the versions out; it never fails the status beside it.
    assert isinstance(parsed, ProjectStatus)
    assert parsed.status == "archived"
    assert parsed.versions == versions


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([], id="not-an-object"),
        pytest.param({}, id="no-info"),
        pytest.param({"info": {"version": "6.0"}}, id="no-name"),
        pytest.param({"info": {"name": "other", "version": "6.0"}}, id="other-project"),
        pytest.param({"info": {"name": "Not Valid!", "version": "6.0"}}, id="bad-name"),
        pytest.param({"info": {"name": "sample-project"}}, id="no-version"),
        pytest.param({"info": {"name": "sample-project", "version": ""}}, id="empty"),
        pytest.param(
            {"info": {"name": "sample-project", "version": "not a version"}},
            id="bad-version",
        ),
    ],
)
def test_a_project_document_about_something_else_names_no_latest(
    payload: object,
) -> None:
    assert parse_latest(SAMPLE_NAME, payload) == LatestReleaseFailed(
        detail="invalid_document"
    )


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        (HttpNotFound(url=SAMPLE_URL), "not_found"),
        (HttpFailed(url=SAMPLE_URL, detail="timeout"), "timeout"),
    ],
)
def test_an_unread_project_document_names_no_latest(
    result: HttpResult, detail: str
) -> None:
    latest = run(PyPIAdapter(FakeFetcher(result)).fetch_latest(SAMPLE_NAME))
    assert latest == LatestReleaseFailed(detail=detail)


# --------------------------------------------------------------------------------------
# PEP 792 project status
# --------------------------------------------------------------------------------------

STATUS_URL = (
    "https://pypi.org/simple/sample-project/?format=application/vnd.pypi.simple.v1+json"
)


def test_the_project_status_is_read_from_the_trimmed_simple_index_page() -> None:
    fetcher = ok({"name": "sample-project", "project-status": {"status": "archived"}})
    status = run(PyPIAdapter(fetcher).fetch_project_status(SAMPLE_NAME))

    assert status == ProjectStatus(
        status="archived", reason=None, url=STATUS_URL, retrieved_at=RETRIEVED_AT
    )
    assert fetcher.requested == [STATUS_URL]
    assert fetcher.kept == [frozenset({"project-status", "name", "versions"})]


@pytest.mark.parametrize(
    ("payload", "status", "reason"),
    [
        pytest.param({}, "active", None, id="no-status-is-active"),
        pytest.param({"project-status": {"status": "active"}}, "active", None),
        pytest.param(
            {"project-status": {"status": "deprecated", "reason": " Use other. "}},
            "deprecated",
            "Use other.",
            id="reason-trimmed",
        ),
        pytest.param(
            {"project-status": {"status": "quarantined", "reason": "  "}},
            "quarantined",
            None,
            id="blank-reason",
        ),
    ],
)
def test_a_simple_index_page_states_a_pep_792_status(
    payload: object, status: str, reason: str | None
) -> None:
    parsed = parse_project_status(payload, url=STATUS_URL, retrieved_at=RETRIEVED_AT)

    assert parsed == ProjectStatus(
        status=status, reason=reason, url=STATUS_URL, retrieved_at=RETRIEVED_AT
    )


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([], id="not-an-object"),
        pytest.param({"project-status": "archived"}, id="status-not-an-object"),
        pytest.param({"project-status": {}}, id="no-status"),
        pytest.param({"project-status": {"status": "retired"}}, id="unknown-status"),
        pytest.param(
            {"project-status": {"status": "archived", "reason": 3}}, id="bad-reason"
        ),
    ],
)
def test_an_unreadable_project_status_is_invalid_not_active(payload: object) -> None:
    assert parse_project_status(
        payload, url=STATUS_URL, retrieved_at=RETRIEVED_AT
    ) == ProjectStatusFailed(detail="invalid_document")


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        (HttpNotFound(url=STATUS_URL), "not_found"),
        (HttpFailed(url=STATUS_URL, detail="timeout"), "timeout"),
    ],
)
def test_an_unread_simple_index_page_states_no_status(
    result: HttpResult, detail: str
) -> None:
    status = run(PyPIAdapter(FakeFetcher(result)).fetch_project_status(SAMPLE_NAME))
    assert status == ProjectStatusFailed(detail=detail)


# --------------------------------------------------------------------------------------
# Files listed by the simple index
# --------------------------------------------------------------------------------------


def _file(filename: str, uploaded: object, **extra: object) -> dict[str, object]:
    return {"filename": filename, "upload-time": uploaded, **extra}


def test_each_listed_file_keeps_its_version_upload_and_constraints() -> None:
    files = parse_index_files(
        SAMPLE_NAME,
        {
            "name": "Sample_Project",
            "files": [
                _file(
                    "sample_project-1.0-cp312-cp312-manylinux_2_17_x86_64.whl",
                    "2024-03-01T00:00:00Z",
                    **{"requires-python": ">=3.9", "yanked": False},
                ),
                _file(
                    "sample-project-1.0.tar.gz",
                    "2024-02-01T00:00:00Z",
                    **{"requires-python": "", "yanked": "broken build"},
                ),
            ],
        },
    )

    assert files == IndexFiles(
        files=(
            IndexFile(
                version="1.0",
                uploaded=datetime(2024, 3, 1, tzinfo=UTC),
                requires_python=">=3.9",
                yanked=False,
                tags=(WheelTag("cp312", "cp312", "manylinux_2_17_x86_64"),),
            ),
            IndexFile(
                version="1.0",
                uploaded=datetime(2024, 2, 1, tzinfo=UTC),
                requires_python=None,
                yanked=True,
                tags=None,
            ),
        )
    )


@pytest.mark.parametrize("uploaded", ["yesterday", None])
def test_a_file_without_a_readable_upload_time_is_kept_undated(
    uploaded: object,
) -> None:
    files = parse_index_files(
        SAMPLE_NAME,
        {
            "name": "sample-project",
            "files": [_file("sample-project-1.0.tar.gz", uploaded)],
        },
    )
    assert isinstance(files, IndexFiles)
    assert [(f.version, f.uploaded) for f in files.files] == [("1.0", None)]


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param(
            _file("sample_project-1.0-py2.7.egg", "2020-01-01T00:00:00Z"), id="egg"
        ),
        pytest.param(
            _file("other-1.0.tar.gz", "2020-01-01T00:00:00Z"), id="other-project"
        ),
        pytest.param({"upload-time": "2020-01-01T00:00:00Z"}, id="no-name"),
        pytest.param("sample-project-1.0.tar.gz", id="not-an-object"),
    ],
)
def test_a_file_that_names_no_version_of_the_project_is_left_out(
    entry: object,
) -> None:
    files = parse_index_files(SAMPLE_NAME, {"name": "sample-project", "files": [entry]})
    assert files == IndexFiles(files=())


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([], id="not-an-object"),
        pytest.param({"name": "sample-project"}, id="no-files"),
        pytest.param({"name": "other", "files": []}, id="other-project"),
        pytest.param({"files": []}, id="no-name"),
    ],
)
def test_an_unreadable_file_list_lists_nothing(payload: object) -> None:
    assert parse_index_files(SAMPLE_NAME, payload) == IndexFilesFailed(
        detail="invalid_document"
    )


def test_the_files_are_read_from_the_trimmed_simple_index_page() -> None:
    fetcher = ok({"name": "sample-project", "files": []})
    files = run(PyPIAdapter(fetcher).fetch_index_files(SAMPLE_NAME))

    assert files == IndexFiles(files=())
    assert fetcher.requested == [STATUS_URL]
    assert fetcher.kept == [frozenset({"name", "files"})]


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        (HttpNotFound(url=STATUS_URL), "not_found"),
        (HttpFailed(url=STATUS_URL, detail="response_too_large"), "response_too_large"),
    ],
)
def test_an_unread_file_list_lists_nothing(result: HttpResult, detail: str) -> None:
    files = run(PyPIAdapter(FakeFetcher(result)).fetch_index_files(SAMPLE_NAME))
    assert files == IndexFilesFailed(detail=detail)


# --------------------------------------------------------------------------------------
# Built files
# --------------------------------------------------------------------------------------


def _files_document(files: list[dict[str, object]]) -> ReleaseDocument:
    target = pypi_target()
    payload = {
        "info": {"name": str(target.name), "version": str(target.version)},
        "urls": files,
    }
    document = parse_release(target, payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    return document


def test_wheel_tags_and_the_sdist_are_read_from_the_release_files() -> None:
    document = _files_document(
        [
            {
                "filename": "pkg-1.0-cp312-cp312-win_amd64.whl",
                "packagetype": "bdist_wheel",
            },
            {"filename": "pkg-1.0-py3-none-any.whl", "packagetype": "bdist_wheel"},
            {"filename": "pkg-1.0.tar.gz", "packagetype": "sdist"},
        ]
    )
    assert document.wheel_tags == (
        WheelTag("cp312", "cp312", "win_amd64"),
        WheelTag("py3", "none", "any"),
    )
    assert document.has_sdist is True


def test_yanked_files_are_not_counted_as_installable() -> None:
    document = _files_document(
        [
            {
                "filename": "pkg-1.0-cp313-cp313-win_amd64.whl",
                "packagetype": "bdist_wheel",
                "yanked": True,
            },
            {"filename": "pkg-1.0.tar.gz", "packagetype": "sdist", "yanked": True},
            {
                "filename": "pkg-1.0-cp312-cp312-win_amd64.whl",
                "packagetype": "bdist_wheel",
            },
        ]
    )
    assert document.wheel_tags == (WheelTag("cp312", "cp312", "win_amd64"),)
    assert document.has_sdist is False
    # Kept apart rather than dropped: an exact pin still installs a yanked file when every
    # file that fits the interpreter is yanked.
    assert document.yanked_wheel_tags == (WheelTag("cp313", "cp313", "win_amd64"),)
    assert document.has_yanked_sdist is True


# --------------------------------------------------------------------------------------
# Wheel core metadata, for a release whose JSON records no dependency list
# --------------------------------------------------------------------------------------

METADATA_BODY = (
    b"Metadata-Version: 2.0\n"
    b"Name: sample-project\n"
    b"Version: 5.2.1\n"
    b"Requires-Dist: botocore>=1.12.0,<1.13.0\n"
    b"Requires-Dist: cycler (>=0.10)\n"
    b"Requires-Dist: pymysql ; extra == 'mysql'\n"
    b"\n"
    b"A long description that is never parsed.\n"
)
METADATA_SHA256 = hashlib.sha256(METADATA_BODY).hexdigest()
WHEEL = "sample_project-5.2.1-py3-none-any.whl"
WHEEL_URL = f"https://files.pythonhosted.org/packages/44/bf/e2874/{WHEEL}"
METADATA_URL = f"{WHEEL_URL}.metadata"


def wheel_entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "filename": WHEEL,
        "packagetype": "bdist_wheel",
        "url": WHEEL_URL,
        "core-metadata": {"sha256": METADATA_SHA256},
        "upload_time_iso_8601": "2024-01-01T00:00:00Z",
        "yanked": False,
    }
    entry.update(overrides)
    return entry


def unrecorded(*files: dict[str, object], requires_dist: object = None) -> object:
    return {
        "info": {
            "name": "sample-project",
            "version": "5.2.1",
            "requires_python": ">=3.8",
            "requires_dist": requires_dist,
            "classifiers": ["Programming Language :: Python :: 3.12"],
        },
        "urls": list(files),
    }


def unrecorded_document(*files: dict[str, object]) -> ReleaseDocument:
    document = parse_release(
        pypi_target(), unrecorded(*files), retrieved_at=RETRIEVED_AT
    )
    assert isinstance(document, ReleaseDocument)
    return document


def test_a_null_dependency_list_points_at_a_wheels_core_metadata() -> None:
    document = unrecorded_document(wheel_entry())
    assert document.dependencies_recorded is False
    assert document.core_metadata == (
        CoreMetadataRef(filename=WHEEL, url=METADATA_URL, sha256=METADATA_SHA256),
    )


def test_a_recorded_dependency_list_needs_no_core_metadata() -> None:
    payload = unrecorded(wheel_entry(), requires_dist=[])
    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)
    assert isinstance(document, ReleaseDocument)
    assert document.core_metadata == ()


@pytest.mark.parametrize(
    "entry",
    [
        wheel_entry(yanked=True),
        wheel_entry(packagetype="sdist"),
        wheel_entry(**{"core-metadata": False}),
        wheel_entry(**{"core-metadata": {"sha256": "not-a-digest"}}),
        wheel_entry(url=f"https://example.com/packages/44/bf/e2874/{WHEEL}"),
        wheel_entry(url=f"http://files.pythonhosted.org/packages/44/bf/e2874/{WHEEL}"),
        wheel_entry(url=f"{WHEEL_URL}?x=1"),
        wheel_entry(
            url="https://files.pythonhosted.org/packages/44/bf/e2874/other.whl"
        ),
        wheel_entry(url=f"https://files.pythonhosted.org/elsewhere/44/{WHEEL}"),
        wheel_entry(url=f"https://files.pythonhosted.org/packages/../x/{WHEEL}"),
    ],
    ids=[
        "yanked",
        "sdist",
        "no-metadata",
        "bad-digest",
        "other-host",
        "plain-http",
        "query",
        "other-file",
        "other-path",
        "dot-segment",
    ],
)
def test_only_a_listed_wheel_on_pypis_file_host_is_used(
    entry: dict[str, object],
) -> None:
    assert unrecorded_document(entry).core_metadata == ()


def test_the_older_metadata_key_is_read_too() -> None:
    entry = wheel_entry()
    entry["data-dist-info-metadata"] = entry.pop("core-metadata")
    assert unrecorded_document(entry).core_metadata != ()


def platform_wheel(tag: str, *, metadata: bool = True) -> dict[str, object]:
    filename = f"sample_project-5.2.1-{tag}.whl"
    entry = wheel_entry(
        filename=filename,
        url=f"https://files.pythonhosted.org/packages/44/bf/e2874/{filename}",
    )
    if not metadata:
        del entry["core-metadata"]
    return entry


def test_one_wheel_is_read_per_operating_system_and_python_major() -> None:
    document = unrecorded_document(
        platform_wheel("cp38-cp38-manylinux1_x86_64"),
        platform_wheel("cp39-cp39-manylinux1_x86_64"),
        platform_wheel("cp38-cp38-macosx_10_9_x86_64"),
        platform_wheel("cp38-cp38-win_amd64"),
        platform_wheel("cp39-cp39-win32"),
    )
    assert [ref.filename for ref in document.core_metadata] == [
        "sample_project-5.2.1-cp38-cp38-manylinux1_x86_64.whl",
        "sample_project-5.2.1-cp38-cp38-macosx_10_9_x86_64.whl",
        "sample_project-5.2.1-cp38-cp38-win_amd64.whl",
    ]


def test_python_2_and_3_wheels_are_read_apart() -> None:
    document = unrecorded_document(
        platform_wheel("py2-none-any"), platform_wheel("py3-none-any")
    )
    assert len(document.core_metadata) == 2


def test_one_universal_wheel_covers_both_python_majors() -> None:
    document = unrecorded_document(platform_wheel("py2.py3-none-any"))
    assert len(document.core_metadata) == 1


def test_a_group_without_readable_metadata_reads_nothing() -> None:
    # The Windows wheel could record dependencies the Linux one does not; with no way to
    # read it, the Linux wheel's list cannot stand for the release.
    document = unrecorded_document(
        platform_wheel("cp38-cp38-manylinux1_x86_64"),
        platform_wheel("cp38-cp38-win_amd64", metadata=False),
    )
    assert document.core_metadata == ()


def test_more_groups_than_the_cap_read_nothing() -> None:
    document = unrecorded_document(
        platform_wheel("cp38-cp38-manylinux1_x86_64"),
        platform_wheel("cp38-cp38-macosx_10_9_x86_64"),
        platform_wheel("cp38-cp38-win_amd64"),
        platform_wheel("cp27-cp27m-manylinux1_x86_64"),
        platform_wheel("cp27-cp27m-macosx_10_9_x86_64"),
        platform_wheel("cp27-cp27m-win_amd64"),
        platform_wheel("py3-none-any"),
    )
    assert document.core_metadata == ()


def core_ref() -> CoreMetadataRef:
    return CoreMetadataRef(filename=WHEEL, url=METADATA_URL, sha256=METADATA_SHA256)


def test_core_metadata_yields_its_requires_dist_entries_verbatim() -> None:
    assert parse_core_metadata(
        core_ref(), METADATA_BODY, retrieved_at=RETRIEVED_AT
    ) == CoreMetadata(
        ref=core_ref(),
        requires_dist=(
            "botocore>=1.12.0,<1.13.0",
            "cycler (>=0.10)",
            "pymysql ; extra == 'mysql'",
        ),
        retrieved_at=RETRIEVED_AT,
    )


def test_a_folded_requires_dist_value_is_unfolded() -> None:
    body = b"Name: sample-project\nVersion: 5.2.1\nRequires-Dist: library\n (>=2)\n"
    ref = CoreMetadataRef(
        filename=WHEEL, url=METADATA_URL, sha256=hashlib.sha256(body).hexdigest()
    )
    metadata = parse_core_metadata(ref, body, retrieved_at=RETRIEVED_AT)
    assert isinstance(metadata, CoreMetadata)
    assert metadata.requires_dist == ("library (>=2)",)
    document = with_core_metadata(unrecorded_document(wheel_entry()), metadata)
    [gate] = select_claims(
        document, TargetId(namespace="pypi", name=CanonicalName("library"))
    )
    assert isinstance(gate, InstallationGate)
    assert gate.expression == ">=2"


def test_core_metadata_that_does_not_match_its_digest_is_refused() -> None:
    assert parse_core_metadata(
        core_ref(), METADATA_BODY + b"Requires-Dist: evil\n", retrieved_at=RETRIEVED_AT
    ) == CoreMetadataFailed(detail="digest_mismatch")


def test_core_metadata_without_a_name_is_not_a_metadata_file() -> None:
    body = b"<html>not metadata</html>"
    ref = CoreMetadataRef(
        filename=WHEEL, url=METADATA_URL, sha256=hashlib.sha256(body).hexdigest()
    )
    assert parse_core_metadata(
        ref, body, retrieved_at=RETRIEVED_AT
    ) == CoreMetadataFailed(detail="invalid_document")


def test_core_metadata_with_no_requirement_records_an_empty_list() -> None:
    body = b"Metadata-Version: 2.1\nName: numpy\nVersion: 2.2.0\n"
    ref = CoreMetadataRef(
        filename=WHEEL, url=METADATA_URL, sha256=hashlib.sha256(body).hexdigest()
    )
    metadata = parse_core_metadata(ref, body, retrieved_at=RETRIEVED_AT)
    assert isinstance(metadata, CoreMetadata)
    document = with_core_metadata(unrecorded_document(wheel_entry()), metadata)
    # An empty list is a record: the release declares no dependency at all.
    assert document.dependencies_recorded is True
    assert all(
        claim.declared_about == PYTHON
        for claim in document.claims
        if isinstance(claim, InstallationGate)
    )


def test_core_metadata_claims_cite_the_file_and_sit_where_requires_dist_would() -> None:
    metadata = parse_core_metadata(core_ref(), METADATA_BODY, retrieved_at=RETRIEVED_AT)
    assert isinstance(metadata, CoreMetadata)
    base = unrecorded_document(wheel_entry())
    document = with_core_metadata(base, metadata)

    assert document.dependencies_recorded is True
    assert document.core_metadata == ()
    order = [claim_evidence_id(claim) for claim in document.claims]
    assert order[0] == "pypi:requires_python"
    assert order[1:4] == [
        "pypi:requires_dist:botocore",
        "pypi:requires_dist:cycler",
        "pypi:requires_dist:pymysql",
    ]
    assert order[4:] == [claim_evidence_id(claim) for claim in base.claims[1:]]

    botocore = select_claims(
        document, TargetId(namespace="pypi", name=CanonicalName("botocore"))
    )
    assert len(botocore) == 1
    gate = botocore[0]
    assert isinstance(gate, InstallationGate)
    assert gate.expression == "<1.13.0,>=1.12.0"
    cycler = select_claims(
        document, TargetId(namespace="pypi", name=CanonicalName("cycler"))
    )[0]
    assert isinstance(cycler, InstallationGate)
    assert cycler.expression == ">=0.10"

    evidence = evidence_index(document)["pypi:requires_dist:botocore"]
    assert isinstance(evidence, VersionConstraintEvidence)
    assert evidence.url == METADATA_URL
    assert evidence.title == f"Core metadata of {WHEEL}"
    assert evidence.provenance == Fetched(retrieved_at=RETRIEVED_AT)
    assert evidence.substantiates == (
        "sample-project 5.2.1 declares Requires-Dist: botocore>=1.12.0,<1.13.0."
    )
    assert [item.id for item in document.evidence][:2] == [
        "pypi:requires_python",
        "pypi:requires_dist:botocore",
    ]


class FakeFiles:
    def __init__(self, result: HttpBytesResult) -> None:
        self.result = result
        self.requested: list[str] = []

    async def get_bytes(self, url: str) -> HttpBytesResult:
        self.requested.append(url)
        return self.result


def test_core_metadata_is_read_from_the_built_url() -> None:
    files = FakeFiles(
        HttpBytesOk(url=METADATA_URL, body=METADATA_BODY, retrieved_at=RETRIEVED_AT)
    )
    adapter = PyPIAdapter(ok({}), files=files)
    assert adapter.reads_core_metadata
    result = run(adapter.fetch_core_metadata(core_ref()))
    assert isinstance(result, CoreMetadata)
    assert files.requested == [METADATA_URL]


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        (HttpNotFound(url=METADATA_URL), "not_found"),
        (HttpFailed(url=METADATA_URL, detail="timeout"), "timeout"),
    ],
)
def test_a_core_metadata_failure_keeps_its_code(
    result: HttpBytesResult, detail: str
) -> None:
    adapter = PyPIAdapter(ok({}), files=FakeFiles(result))
    assert run(adapter.fetch_core_metadata(core_ref())) == CoreMetadataFailed(
        detail=detail
    )


def test_an_adapter_without_a_file_fetcher_reads_no_core_metadata() -> None:
    adapter = PyPIAdapter(ok({}))
    assert not adapter.reads_core_metadata
    assert run(adapter.fetch_core_metadata(core_ref())) == CoreMetadataFailed(
        detail="unsupported"
    )


@pytest.mark.parametrize(
    ("provides", "requires", "expected"),
    [
        (
            ["Socks", "use_chardet"],
            ["a; extra == 'security'"],
            {"socks", "use-chardet", "security"},
        ),
        (["socks"], ['b; "TLS" == extra and python_version < "4"'], {"socks", "tls"}),
        (None, ["a; extra == 'x'"], None),
        ([], ["a; extra == 'x'"], None),
        (["x"], None, None),
    ],
)
def test_provided_extras_join_provides_extra_with_marker_extras(
    provides: object, requires: object, expected: set[str] | None
) -> None:
    payload = load("pypi_sample_project_5.2.1.json")
    payload["info"]["provides_extra"] = provides
    payload["info"]["requires_dist"] = requires

    document = parse_release(pypi_target(), payload, retrieved_at=RETRIEVED_AT)

    assert isinstance(document, ReleaseDocument)
    assert document.provided_extras == (
        None if expected is None else frozenset(expected)
    )
