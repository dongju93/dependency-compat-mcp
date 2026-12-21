"""Tests pinning the summary templates (04 "`summary`는 evidence보다 강한 주장을 하지 않는다").

No type can prove that a sentence does not overclaim, so the guarantee is procedural: the
full template list is asserted here verbatim, and every summary the two tools can produce
is asserted to be one of those templates instantiated. Adding or reshaping a sentence
therefore fails this test until a human agrees to the new wording.
"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from dependency_compat_mcp.domain.claims import (
    EolNotApplicable,
    EolPublished,
    EolUnavailable,
    EolUnpublished,
    Fetched,
    MarkerCondition,
    NarrativeEvidence,
    ReleaseFacts,
    SourceCheck,
    VersionConstraintEvidence,
)
from dependency_compat_mcp.domain.context import (
    ContextAvailable,
    ContextConstraint,
    ContextUnknown,
    ReleaseLifecycle,
    RuntimeEol,
)
from dependency_compat_mcp.domain.diagnostics import (
    CAUSE_KINDS,
    ClaimGuard,
    ConditionalClaim,
    DecisionCause,
    Notice,
    UnprovenClaim,
)
from dependency_compat_mcp.domain.errors import InvariantViolation
from dependency_compat_mcp.domain.evaluate import (
    EvaluationInput,
    Supported,
    Unknown,
    UnknownReason,
    Unsupported,
    evaluate,
)
from dependency_compat_mcp.domain.relations import (
    ResolvedRelation,
    UnsupportedRelation,
    resolve_relation,
)
from dependency_compat_mcp.domain.summaries import (
    TEMPLATES,
    _platform_sentences,
    render_target,
    summarise_context,
    summarise_verdict,
)
from dependency_compat_mcp.domain.targets import Target, TargetId, parse_target

FRAMEWORK = parse_target("pypi", "example-framework", "5.2")
PYTHON = parse_target("runtime", "python", "3.13.0")
PYTHON_ID = TargetId.of(PYTHON)


def relation_of(subject: Target, counterpart: Target) -> ResolvedRelation:
    resolution = resolve_relation(subject, counterpart)
    assert isinstance(resolution, ResolvedRelation)
    return resolution


PYTHON_RELATION = relation_of(FRAMEWORK, PYTHON)
REVERSED_RELATION = relation_of(PYTHON, FRAMEWORK)
DIST_RELATION = relation_of(FRAMEWORK, parse_target("pypi", "example-library", "2.0"))

EXPECTED_TEMPLATES: tuple[str, ...] = (
    "{declared_about} satisfies {declaring}'s {rule}, "
    "backed by {evidence_count} source(s).",
    "{declaring} excludes {declared_about} via {rule}, "
    "backed by {evidence_count} source(s).",
    " Declared range: {expression}.",
    " Declared range: none; the requirement names no version specifier.",
    " Declared ranges: {expressions}.",
    "{range} where {marker}",
    " Within that range, {declared_about} fails {clauses}.",
    " {declared_about} is a pre-release; its version number is within the range, but npm "
    "matches a pre-release only against a range that names a pre-release of the same "
    "major.minor.patch.",
    " {declaring} lists {package} as a regular dependency rather than a peer, so npm "
    "installs a {package} release within that range for {declaring} alone, nested "
    "beside a different {package} the project uses; the two do not share one copy.",
    " {declaring} lists {package} as a peer, so it uses the project's own {package}; "
    "npm 7 and later stop the install with ERESOLVE when the project depends on "
    "{declared_about} directly, unless --legacy-peer-deps or --force is set.",
    " A Python environment holds one copy of {package}, so pip and uv cannot install "
    "{declaring} together with {declared_about}; pip 20.3 and later stop with "
    "ResolutionImpossible.",
    " pip does not install {declaring} on {declared_about}: a pinned install finds no "
    "matching distribution, and an unpinned one picks another {package} release: the "
    "newest whose Requires-Python admits it and that has a file installable there, if "
    "any.",
    " On PyPI's index now, that is {package} {picked}.",
    " {declaring} declares no engines.node range, so npm checks no Node.js version "
    "when installing it; its publisher states nothing about which versions it runs on.",
    "No release was found for {declaring} or {declared_about}, "
    "so the pair was not evaluated.",
    "No release was found for {declaring}, so the pair was not evaluated.",
    "No release was found for {declared_about}, so the pair was not evaluated.",
    " The {registry} registry has no package named {package}.",
    " npm package names are case-sensitive, and a package named {suggestion} exists.",
    " The {registry} registry lists {latest} as the latest release of {package}.",
    " {index} lists {latest} as the newest {runtime} release.",
    " Its newest release in the {line} line is {newest}.",
    "A required source could not be read, so {declaring} and {declared_about} "
    "were not evaluated.",
    "No relation rule is registered for {subject} and {counterpart} "
    "in an allowed direction.",
    " {target} can be compared only with {options}.",
    " Each can be compared only with {options}.",
    "Explicit statements about {declared_about} disagree, so {declaring} was not judged.",
    "No source relating {declaring} to {declared_about} was found.",
    "{declaring} declares no relationship to {declared_about}.",
    " {declared_about} does declare a requirement on {declaring}; swap the two "
    "arguments to have that declaration evaluated.",
    " {declared_about} does declare a requirement on {declaring}, but only where "
    "{marker} holds; swap the two arguments and state the extras or environment it "
    "reads to have that declaration evaluated.",
    " {lookalike} names a package, not the {runtime} runtime; to check against the "
    'runtime itself, pass namespace "runtime" with name "{runtime}".',
    " Both arguments name {package}; a release declares nothing about other releases of "
    "its own package, and whether moving between two releases breaks anything is not "
    "something this check can answer.",
    " The two releases state different {runtime} requirements: {ranges}.",
    " Their default dependencies differ, older to newer: {changes}.",
    " Their default dependencies differ too; the same_package_dependencies_changed "
    "notice lists each change.",
    " None of {declaring}'s wheels is built for {declared_about}{platform}, so pip would "
    "build it from the source distribution.",
    " None of {declaring}'s wheels is built for {declared_about}{platform}, and no "
    "source distribution is published, so pip cannot install it there.",
    " {declaring} also installs a separate copy of {package} under an alias; the "
    "package reaches that copy only by the alias, so it does not answer this check.",
    " {declaring} marks {package} as an optional peer in peerDependenciesMeta but gives "
    "it no range in peerDependencies, so npm checks no version of it.",
    " {declaring} lists {package} in devDependencies, which npm installs only when "
    "{declaring} itself is the project being installed, never for a project that "
    "depends on it, so its range there is not a requirement.",
    " {declaring} requires {package} only where {marker}; the extras this install "
    "selects do not satisfy that, so pip does not install {package} for it.",
    " {declaring} requires {package} only where {marker}; that does not hold in the "
    "stated environment, so pip does not install {package} for it.",
    " {target}'s Requires-Python {expression} excludes the stated Python {python}, so "
    "pip does not install {target} in that environment.",
    " {target} provides no extra named {extras}; pip warns and installs it without "
    "{that}.",
    " None of {target}'s wheels is built for the stated CPython {python}{platform}, so "
    "pip would build it from the source distribution there.",
    " None of {target}'s wheels is built for the stated CPython {python}{platform}, and "
    "no source distribution is published, so pip cannot install it there.",
    " npm warns (EBADENGINE) when installing {declaring} on {declared_about}, which its "
    "engines.node range leaves out, and refuses when engine-strict is set.",
    " {declaring} ships its own copy of {package} (bundleDependencies), so npm uses that "
    "copy rather than installing a {package} release from the registry.",
    " {declared_about} installs only on {platforms}; npm refuses it on other platforms, "
    "and skips it when it is an optional dependency.",
    " The stated platform, {stated}, is not one of them.",
    " {declaring} installs only on {platforms}, so npm refuses it on the stated "
    "platform, {stated}.",
    " nodejs.org publishes no official build of {declared_about} for the stated "
    "platform, {stated}.",
    " {declared_about}'s release line reached end of life on {eol_at}, so its "
    "maintainers no longer publish fixes for it.",
    " The newest {package} release that {declaring}'s range admits is {newest}.",
    " {target} has been yanked from PyPI; pip installs it only when that exact version "
    "is pinned.",
    " {target} is marked deprecated by its publisher, and npm warns when installing it.",
    " PyPI marks the {project} project as archived: its maintainers expect no further "
    "releases.",
    " PyPI marks the {project} project as deprecated: its maintainers consider it "
    "obsolete.",
    " PyPI has quarantined the {project} project: it holds the project unsafe and "
    "serves none of its files, so pip cannot install it.",
    "{declaring}'s requirement for {declared_about} is conditional on {expression}; "
    "the request does not state the environment it reads, so compatibility is "
    "unknown.",
    "{declaring}'s requirement for {declared_about} applies only when {expression} is "
    "selected; the request does not state its extras, so compatibility is unknown.",
    " Where it applies, its declared range {range} admits {declared_about}.",
    " Where it applies, its declared range {range} includes {declared_about} but has "
    "no upper bound.",
    " Where it applies, its declared range {range} excludes {declared_about}.",
    "{declaring}'s {rule} has no upper bound and {declared_about} was released after it, "
    "so support for it was never stated.",
    "{declaring}'s {rule} has no upper bound and no publication date was available to "
    "order it against {declared_about}, so support for it was never stated.",
    "{declared_about} had already reached end of life when {declaring} was released, "
    "so {declaring}'s {rule} never stated support for it.",
    "{declaring}'s {rule} has no upper bound and {declared_about}'s official support "
    "schedule could not be read, so whether it was still supported was not checked.",
    "{declaring} only enumerates {declared_about} in classifiers, "
    "which cannot carry a verdict on their own.",
    "{declaring}'s stated range does not cover {declared_about}, "
    "so it neither includes nor excludes it.",
    "{declared_about} is older than every version {declaring}'s stated range names, "
    "so that range neither includes nor excludes it.",
    "{declared_about} is newer than every version {declaring}'s stated range names, "
    "so that range neither includes nor excludes it.",
    "{declaring}'s declared expression could not be compared with {declared_about} "
    "under a single version scheme.",
    "{declaring} declares {declared_about}'s package by a URL, path, repository or tag "
    "rather than a version range, so that declaration neither admits nor excludes it.",
    " {declaring} is the latest release its registry lists, so no newer release states it.",
    " {additional_count} further cause(s) are listed in decision_causes.",
    " The arguments were read in reverse: the declaration comes from {declaring}.",
    "{target}: {constraint_count} declared constraint(s) from registry metadata.",
    " It requires {runtime} {expression}.",
    " It states support for {runtime} {expression}.",
    " It excludes {runtime} {expression}.",
    " Conditional on an extra or environment marker: {conditional_count} of them.",
    " Skipped by pip in the stated install, because their marker does not hold there: "
    "{skipped_count} of them.",
    " Optional, so npm can leave them uninstalled: {optional_count} of them.",
    "No release was found for {target}, so no compatibility context was collected.",
    "A required source for {target} could not be read, "
    "so no compatibility context was collected.",
    "No compatibility context was found for {target}.",
    " Its npm manifest lists no dependencies, peerDependencies, optionalDependencies or "
    "engines.node range.",
    " Its PyPI metadata lists no Requires-Python and no Requires-Dist.",
    " PyPI's metadata for {declaring} records no dependency list, so a requirement on "
    "{declared_about} is not ruled out.",
    " PyPI's metadata for {target} records no dependency list, so its package "
    "requirements may be missing here.",
    " Its wheels are built for CPython {versions} on at least one platform; other "
    "CPython versions build it from the source distribution.",
    " Its wheels are built for CPython {versions} on at least one platform, and no "
    "source distribution is published for other CPython versions.",
    " Its Requires-Python {expression} excludes the stated Python {python}, so pip does "
    "not install it in that environment.",
    " It provides no extra named {extras}; pip warns and installs it without {that}.",
    " None of its wheels is built for the stated CPython {python}{platform}, so pip "
    "would build it from the source distribution there.",
    " None of its wheels is built for the stated CPython {python}{platform}, and no "
    "source distribution is published, so pip cannot install it there.",
    " Its manifest limits installation to {platforms}; npm refuses to install it on "
    "other platforms, and skips it when it is an optional dependency.",
    " The {source} lookup for {target} failed: {failure}.",
    "{target} was released on {released_at}; "
    "its release line reaches end of life on {eol_at}.",
    "{target} was released on {released_at}; "
    "its release line reached end of life on {eol_at}.",
    "{target} was released on {released_at}; "
    "its publisher states no end-of-life date for the release line.",
    "{target} was released on {released_at}; "
    "its official support schedule could not be read.",
)

UNKNOWN_REASONS: tuple[UnknownReason, ...] = (
    "release_not_found",
    "lookup_failed",
    "relation_not_supported",
    "conflicting_evidence",
    "insufficient_evidence",
    "evidence_not_found",
    "no_declared_relationship",
)


def test_the_template_list_is_pinned() -> None:
    assert TEMPLATES == EXPECTED_TEMPLATES


def test_templates_are_unique() -> None:
    assert len(set(TEMPLATES)) == len(TEMPLATES)


def test_render_target_shows_the_evaluated_identity() -> None:
    assert render_target(FRAMEWORK) == "pypi:example-framework 5.2"
    assert render_target(PYTHON) == "runtime:python 3.13.0"


# --------------------------------------------------------------------------------------
# check_compatibility summaries
# --------------------------------------------------------------------------------------


def test_supported_summary_names_both_sides_and_the_rule() -> None:
    summary = summarise_verdict(
        Supported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
        PYTHON_RELATION,
    )
    assert summary == (
        "runtime:python 3.13.0 satisfies pypi:example-framework 5.2's Requires-Python, "
        "backed by 1 source(s)."
    )


def test_unsupported_summary_counts_the_verdict_evidence() -> None:
    summary = summarise_verdict(
        Unsupported(verdict_evidence_ids=("ev-1", "ev-2"), notices=(), limitations=()),
        DIST_RELATION,
    )
    assert "backed by 2 source(s)" in summary
    assert "via Requires-Dist" in summary


def _range(
    identifier: str, expression: str, marker: str | None = None
) -> VersionConstraintEvidence:
    return VersionConstraintEvidence(
        id=identifier,
        tier="A",
        source_type="registry_metadata",
        title="Distribution metadata",
        url="https://pypi.org/pypi/example-framework/5.2/json",
        substantiates="The declared installation gate.",
        expression=expression,
        scheme="pep440",
        provenance=Fetched(retrieved_at=datetime(2026, 8, 12, tzinfo=UTC)),
        marker=marker,
    )


def test_a_summary_names_the_field_its_evidence_was_declared_in() -> None:
    """An npm peer range reads as peerDependencies, not as the rule's own name."""
    peer = replace(_range("ev-1", "<2.0,>=1.4.36"), declared_in="peerDependencies")
    summary = summarise_verdict(
        Unsupported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
        DIST_RELATION,
        evidence=(peer,),
    )
    assert "via peerDependencies" in summary


def test_a_summary_falls_back_to_the_rule_field_when_fields_differ() -> None:
    evidence = (
        replace(_range("ev-1", ">=1"), declared_in="peerDependencies"),
        replace(_range("ev-2", ">=1"), declared_in="dependencies"),
    )
    summary = summarise_verdict(
        Unsupported(verdict_evidence_ids=("ev-1", "ev-2"), notices=(), limitations=()),
        DIST_RELATION,
        evidence=evidence,
    )
    assert "via Requires-Dist" in summary


def test_a_decided_verdict_quotes_the_range_it_rests_on() -> None:
    """The caller learns *why* without opening the evidence list."""
    summary = summarise_verdict(
        Unsupported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
        DIST_RELATION,
        evidence=(_range("ev-1", "<2.0,>=1.4.36"), _range("ev-2", ">=9")),
    )
    assert summary.endswith(" Declared range: <2.0,>=1.4.36.")
    assert ">=9" not in summary


def test_each_distinct_range_is_quoted_once_and_narrative_evidence_never() -> None:
    narrative = NarrativeEvidence(
        id="ev-3",
        tier="C",
        source_type="registry_classifier",
        title="Classifiers",
        url="https://pypi.org/project/example-framework/5.2/",
        substantiates="Lists Python 3.13.",
        provenance=Fetched(retrieved_at=datetime(2026, 8, 12, tzinfo=UTC)),
    )
    summary = summarise_verdict(
        Supported(
            verdict_evidence_ids=("ev-1", "ev-2", "ev-3"),
            notices=(),
            limitations=(),
        ),
        PYTHON_RELATION,
        evidence=(_range("ev-1", ">=3.10"), _range("ev-2", ">=3.10"), narrative),
    )
    assert summary.count("Declared range:") == 1
    assert summary.endswith(" Declared range: >=3.10.")


def test_a_bare_requirement_is_described_rather_than_quoted_empty() -> None:
    """zope.interface 7.1.1 declares `Requires-Dist: setuptools` with no specifier."""
    summary = summarise_verdict(
        Supported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
        DIST_RELATION,
        evidence=(_range("ev-1", ""),),
    )
    assert summary.endswith(
        " Declared range: none; the requirement names no version specifier."
    )
    assert "Declared range: ." not in summary


def test_several_distinct_ranges_share_one_sentence() -> None:
    """pandas 2.2.3 splits its numpy requirement by `python_version`."""
    summary = summarise_verdict(
        Supported(verdict_evidence_ids=("ev-1", "ev-2"), notices=(), limitations=()),
        DIST_RELATION,
        evidence=(_range("ev-1", ">=1.22.4"), _range("ev-2", "")),
    )
    assert summary.endswith(" Declared ranges: >=1.22.4; none.")
    assert "Declared range:" not in summary


def test_each_listed_range_names_the_marker_that_guards_it() -> None:
    """pandas 2.2.3's numpy ranges each apply to one span of Python versions."""
    summary = summarise_verdict(
        Supported(
            verdict_evidence_ids=("ev-1", "ev-2", "ev-3"), notices=(), limitations=()
        ),
        DIST_RELATION,
        evidence=(
            _range("ev-1", ">=1.22.4", 'python_version < "3.11"'),
            _range("ev-2", ">=1.23.2", 'python_version == "3.11"'),
            _range("ev-3", ">=1.26.0", 'python_version >= "3.12"'),
        ),
    )
    assert summary.endswith(
        ' Declared ranges: >=1.22.4 where python_version < "3.11"; >=1.23.2 where '
        'python_version == "3.11"; >=1.26.0 where python_version >= "3.12".'
    )


def test_a_range_under_no_marker_or_several_is_listed_bare() -> None:
    summary = summarise_verdict(
        Supported(
            verdict_evidence_ids=("ev-1", "ev-2", "ev-3", "ev-4"),
            notices=(),
            limitations=(),
        ),
        DIST_RELATION,
        evidence=(
            _range("ev-1", ">=1", 'python_version < "3.11"'),
            _range("ev-2", ">=1", 'python_version >= "3.13"'),
            _range("ev-3", ">=2"),
            _range("ev-4", "", 'sys_platform == "win32"'),
        ),
    )
    assert summary.endswith(
        ' Declared ranges: >=1; >=2; none where sys_platform == "win32".'
    )


def test_a_single_range_is_quoted_without_its_marker() -> None:
    """One range is the whole answer; the marker stays in the evidence."""
    summary = summarise_verdict(
        Supported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
        DIST_RELATION,
        evidence=(_range("ev-1", ">=1.26.0", 'python_version >= "3.12"'),),
    )
    assert summary.endswith(" Declared range: >=1.26.0.")


def _unsupported_by(expression: str) -> str:
    return summarise_verdict(
        Unsupported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
        DIST_RELATION,
        evidence=(_range("ev-1", expression),),
    )


def test_an_unsupported_summary_names_the_clause_the_release_fails() -> None:
    """fastapi 0.115.0 lists seven pydantic clauses; one of them rules 2.1.0 out."""
    summary = _unsupported_by("!=1.5,!=2.0,!=2.1,<3,>=1.4")

    assert summary.endswith(
        " Declared range: !=1.5,!=2.0,!=2.1,<3,>=1.4. Within that range, "
        "pypi:example-library 2.0 fails !=2.0."
    )


def test_every_failing_clause_is_named() -> None:
    summary = _unsupported_by("!=2,!=2.0,<3,>=1")

    assert summary.endswith(
        " Within that range, pypi:example-library 2.0 fails !=2 and !=2.0."
    )


@pytest.mark.parametrize(
    "expression",
    [
        # Two clauses read at a glance.
        "<2.0,>=1.4.36",
        # Every clause fails: the range itself is the answer.
        ">=3,>=4,>=5",
    ],
)
def test_no_clause_sentence_when_the_range_already_shows_it(expression: str) -> None:
    assert "Within that range" not in _unsupported_by(expression)


def test_an_unknown_verdict_quotes_no_range() -> None:
    summary = summarise_verdict(
        Unknown(reason="evidence_not_found", notices=(), limitations=()),
        PYTHON_RELATION,
        evidence=(_range("ev-1", ">=3.10"),),
    )
    assert "Declared range" not in summary


def test_a_reversed_reading_is_disclosed() -> None:
    """Without this clause the caller cannot tell it swapped the arguments (04)."""
    summary = summarise_verdict(
        Supported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
        REVERSED_RELATION,
    )
    assert summary.endswith(
        " The arguments were read in reverse: the declaration comes from "
        "pypi:example-framework 5.2."
    )


@pytest.mark.parametrize(
    "reason",
    [
        reason
        for reason in UNKNOWN_REASONS
        # Handled by the cause-specific tests below: it is the one reason that cannot be
        # constructed without a cause, and the one whose sentence is chosen from one.
        if reason not in ("relation_not_supported", "insufficient_evidence")
    ],
)
def test_every_unknown_reason_has_a_summary(reason: UnknownReason) -> None:
    summary = summarise_verdict(
        Unknown(reason=reason, notices=(), limitations=()), PYTHON_RELATION
    )
    assert summary
    assert "{" not in summary


# --------------------------------------------------------------------------------------
# `insufficient_evidence` is narrated from its causes
# --------------------------------------------------------------------------------------


def _insufficient(*causes: DecisionCause) -> Unknown:
    return Unknown(
        reason="insufficient_evidence", notices=(), limitations=(), causes=causes
    )


def _unproven(kind: str) -> DecisionCause:
    return UnprovenClaim(
        kind=kind,  # pyrefly: ignore[bad-argument-type]
        evidence_ids=("ev-1",),
    )


def _guarded(kind: str, expression: str, *variables: str) -> DecisionCause:
    return ConditionalClaim(
        condition=ClaimGuard(
            kind=kind,  # pyrefly: ignore[bad-argument-type]
            expression=expression,
            variables=variables,
        ),
        evidence_ids=("ev-1",),
    )


@pytest.mark.parametrize(
    ("kind", "quoted"),
    [
        ("open_upper_bound", True),
        ("release_order_unavailable", True),
        ("stale_lower_bound", True),
        ("lifecycle_unavailable", True),
        ("claim_outside_range", True),
        ("declared_without_range", False),
        ("uncomparable_claim", False),
    ],
)
def test_a_lead_cause_quotes_the_range_it_is_about(kind: str, quoted: bool) -> None:
    """eslint 9.15.0 x node 21.0.0 names the range that leaves 21.0.0 out."""
    summary = summarise_verdict(
        _insufficient(_unproven(kind)),
        PYTHON_RELATION,
        evidence=(_range("ev-1", ">=3.10"),),
    )
    assert summary.endswith(" Declared range: >=3.10.") is quoted


def test_the_lead_range_comes_before_the_count_of_further_causes() -> None:
    summary = summarise_verdict(
        _insufficient(_unproven("open_upper_bound"), _unproven("tier_c_only")),
        PYTHON_RELATION,
        evidence=(_range("ev-1", ">=3.10"),),
    )
    assert summary.endswith(
        " Declared range: >=3.10. 1 further cause(s) are listed in decision_causes."
    )


@pytest.mark.parametrize("kind", CAUSE_KINDS)
def test_every_cause_kind_has_a_summary(kind: str) -> None:
    """A cause with no sentence would silently fall back to naming the category."""
    cause = (
        _guarded("environment_marker", 'sys_platform == "win32"', "sys_platform")
        if kind == "conditional_claim"
        else _unproven(kind)
    )
    summary = summarise_verdict(_insufficient(cause), PYTHON_RELATION)
    assert summary
    assert "{" not in summary


def test_an_environment_marker_cause_quotes_the_marker() -> None:
    summary = summarise_verdict(
        _insufficient(
            _guarded("environment_marker", 'sys_platform == "win32"', "sys_platform")
        ),
        PYTHON_RELATION,
    )
    assert summary == (
        "pypi:example-framework 5.2's requirement for runtime:python 3.13.0 is conditional "
        'on sys_platform == "win32"; the request does not state the environment it '
        "reads, so compatibility is unknown."
    )


def test_an_extra_marker_cause_says_it_is_an_extra() -> None:
    summary = summarise_verdict(
        _insufficient(_guarded("extra_marker", 'extra == "argon2"', "extra")),
        PYTHON_RELATION,
    )
    assert 'extra == "argon2"' in summary
    assert "does not state its extras" in summary


def test_the_summary_narrates_the_first_cause_and_counts_the_rest() -> None:
    """The leading cause is fixed by `CAUSE_KINDS`, so the sentence cannot drift."""
    verdict = _insufficient(
        _unproven("tier_c_only"),
        _guarded("environment_marker", 'sys_platform == "win32"', "sys_platform"),
    )
    summary = summarise_verdict(verdict, PYTHON_RELATION)

    assert verdict.causes[0] == _guarded(
        "environment_marker", 'sys_platform == "win32"', "sys_platform"
    )
    assert summary.startswith(
        "pypi:example-framework 5.2's requirement for runtime:python 3.13.0 is conditional"
    )
    assert summary.endswith(" 1 further cause(s) are listed in decision_causes.")


def test_an_open_upper_bound_on_the_latest_release_says_no_newer_one_exists() -> None:
    summary = summarise_verdict(
        _insufficient(_unproven("open_upper_bound")),
        PYTHON_RELATION,
        declaring_is_latest=True,
    )
    assert summary.endswith(
        " pypi:example-framework 5.2 is the latest release its registry lists, "
        "so no newer release states it."
    )


def test_the_latest_sentence_follows_only_an_open_upper_bound() -> None:
    """Narrated after any other cause, the sentence would explain nothing about it."""
    summary = summarise_verdict(
        _insufficient(_unproven("tier_c_only")),
        PYTHON_RELATION,
        declaring_is_latest=True,
    )
    assert "latest release" not in summary


def test_a_single_cause_gets_no_additional_clause() -> None:
    summary = summarise_verdict(
        _insufficient(_unproven("tier_c_only")), PYTHON_RELATION
    )
    assert "further cause" not in summary


def test_an_unresolved_relation_gets_the_relation_not_supported_summary() -> None:
    unresolved = UnsupportedRelation(subject=PYTHON, counterpart=PYTHON)
    summary = summarise_verdict(
        Unknown(reason="relation_not_supported", notices=(), limitations=()), unresolved
    )
    assert summary == (
        "No relation rule is registered for runtime:python 3.13.0 and "
        "runtime:python 3.13.0 in an allowed direction. "
        "Each can be compared only with a PyPI release."
    )


@pytest.mark.parametrize(
    ("subject", "counterpart", "tail"),
    [
        (
            ("npm", "react", "19.0.0"),
            ("pypi", "django", "5.1.4"),
            " npm:react 19.0.0 can be compared only with another npm release or "
            "runtime:node. pypi:django 5.1.4 can be compared only with another PyPI "
            "release or runtime:python.",
        ),
        (
            ("pypi", "django", "5.1.4"),
            ("runtime", "node", "22.12.0"),
            " pypi:django 5.1.4 can be compared only with another PyPI release or "
            "runtime:python. runtime:node 22.12.0 can be compared only with an npm "
            "release.",
        ),
        (
            ("runtime", "python", "3.12.0"),
            ("runtime", "node", "22.12.0"),
            " runtime:python 3.12.0 can be compared only with a PyPI release. "
            "runtime:node 22.12.0 can be compared only with an npm release.",
        ),
    ],
)
def test_an_unsupported_pair_names_what_each_side_can_be_compared_with(
    subject: tuple[str, str, str], counterpart: tuple[str, str, str], tail: str
) -> None:
    """Read from the rule table, so a caller who paired the wrong two finds the partner."""
    unresolved = UnsupportedRelation(
        subject=parse_target(*subject), counterpart=parse_target(*counterpart)
    )
    summary = summarise_verdict(
        Unknown(reason="relation_not_supported", notices=(), limitations=()), unresolved
    )
    assert summary.endswith(" in an allowed direction." + tail)


def test_relation_not_supported_cannot_describe_a_resolved_relation() -> None:
    with pytest.raises(InvariantViolation):
        summarise_verdict(
            Unknown(reason="relation_not_supported", notices=(), limitations=()),
            PYTHON_RELATION,
        )


def test_an_unresolved_relation_cannot_carry_a_decided_verdict() -> None:
    with pytest.raises(InvariantViolation):
        summarise_verdict(
            Supported(verdict_evidence_ids=("ev-1",), notices=(), limitations=()),
            UnsupportedRelation(subject=PYTHON, counterpart=PYTHON),
        )


# --------------------------------------------------------------------------------------
# get_compatibility_context summaries
# --------------------------------------------------------------------------------------


def _constraint() -> ContextConstraint:
    return ContextConstraint(
        relation="requires",
        counterpart=PYTHON_ID,
        version_expression=">=3.10",
        version_scheme="pep440",
        condition=None,
        explanation="The distribution requires this runtime range.",
        evidence_ids=("ev-1",),
    )


def test_an_available_context_counts_the_constraints_it_carries() -> None:
    summary = summarise_context(
        ContextAvailable(
            constraints=(_constraint(),), lifecycle=None, notices=(), limitations=()
        ),
        FRAMEWORK,
    )
    assert summary == (
        "pypi:example-framework 5.2: 1 declared constraint(s) from registry metadata. "
        "It requires runtime:python >=3.10."
    )


def test_an_available_context_names_only_unconditional_runtime_ranges() -> None:
    """A dependency's range or a marker-guarded one stays in the constraint list."""
    dependency = replace(
        _constraint(),
        counterpart=TargetId.of(parse_target("pypi", "asgiref", "3.8.1")),
        version_expression=">=3.8.1",
    )
    guarded = replace(
        _constraint(),
        version_expression="<3.13",
        condition=MarkerCondition(
            expression='sys_platform == "win32"', decidability="environment_dependent"
        ),
    )
    empty = replace(_constraint(), relation="supports", version_expression="")
    node = replace(
        _constraint(),
        relation="supports",
        counterpart=TargetId.of(parse_target("runtime", "node", "20.0.0")),
        version_expression="^18.18.0 || >=20.9.0",
        version_scheme="semver",
    )
    summary = summarise_context(
        ContextAvailable(
            constraints=(
                _constraint(),
                dependency,
                guarded,
                _constraint(),
                empty,
                node,
            ),
            lifecycle=None,
            notices=(),
            limitations=(),
        ),
        FRAMEWORK,
    )
    assert summary == (
        "pypi:example-framework 5.2: 6 declared constraint(s) from registry metadata. "
        "It requires runtime:python >=3.10. "
        "It states support for runtime:node ^18.18.0 || >=20.9.0. "
        "Conditional on an extra or environment marker: 1 of them."
    )


def test_an_available_context_counts_conditional_and_optional_constraints() -> None:
    """vite 6.0.0 declares 16 constraints, most of them optional peers."""
    extra = replace(
        _constraint(),
        counterpart=TargetId.of(parse_target("pypi", "h2", "4.1.0")),
        condition=MarkerCondition(
            expression='extra == "http2"', decidability="extra_guarded"
        ),
    )
    optional = replace(
        _constraint(),
        counterpart=TargetId.of(parse_target("pypi", "brotli", "1.1.0")),
        optional=True,
    )
    summary = summarise_context(
        ContextAvailable(
            constraints=(_constraint(), extra, extra, optional),
            lifecycle=None,
            notices=(),
            limitations=(),
        ),
        FRAMEWORK,
    )
    assert summary == (
        "pypi:example-framework 5.2: 4 declared constraint(s) from registry metadata. "
        "It requires runtime:python >=3.10. "
        "Conditional on an extra or environment marker: 2 of them. "
        "Optional, so npm can leave them uninstalled: 1 of them."
    )


def _lifecycle(eol: RuntimeEol, as_of: datetime | None = None) -> ContextAvailable:
    return ContextAvailable(
        constraints=(),
        lifecycle=ReleaseLifecycle(
            released_at=datetime(2024, 10, 7, tzinfo=UTC), eol=eol, as_of=as_of
        ),
        notices=(),
        limitations=(),
    )


def test_a_published_end_of_life_is_named_with_its_date() -> None:
    summary = summarise_context(
        _lifecycle(EolPublished(at=datetime(2029, 10, 31, tzinfo=UTC))), PYTHON
    )
    assert summary == (
        "runtime:python 3.13.0 was released on 2024-10-07; "
        "its release line reaches end of life on 2029-10-31."
    )


@pytest.mark.parametrize(
    ("as_of", "verb"),
    [
        (datetime(2029, 10, 30, 23, 59, tzinfo=UTC), "reaches"),
        (datetime(2029, 10, 31, 0, 0, tzinfo=UTC), "reached"),
        (datetime(2030, 1, 5, 12, 0, tzinfo=UTC), "reached"),
    ],
)
def test_a_passed_end_of_life_is_stated_in_the_past(as_of: datetime, verb: str) -> None:
    """Measured against when the schedule was read, so a caller with no clock of its own
    does not read a date that has already gone by as one still ahead."""
    summary = summarise_context(
        _lifecycle(EolPublished(at=datetime(2029, 10, 31, tzinfo=UTC)), as_of), PYTHON
    )
    assert summary == (
        "runtime:python 3.13.0 was released on 2024-10-07; "
        f"its release line {verb} end of life on 2029-10-31."
    )


def test_dates_are_rendered_at_the_precision_upstream_published() -> None:
    """Midnight UTC is the adapter's comparable form, not a time anyone announced."""
    summary = summarise_context(
        _lifecycle(EolPublished(at=datetime(2029, 10, 31, tzinfo=UTC))), PYTHON
    )
    assert "T00:00:00" not in summary


def test_an_unannounced_end_of_life_is_not_worded_as_an_unreadable_one() -> None:
    """The distinction `EolUnpublished` and `EolUnavailable` exist for, in one sentence."""
    unpublished = summarise_context(_lifecycle(EolUnpublished()), PYTHON)
    unavailable = summarise_context(
        _lifecycle(EolUnavailable(detail="timeout")), PYTHON
    )

    assert "publisher states no end-of-life date" in unpublished
    assert "support schedule could not be read" in unavailable
    assert unpublished != unavailable


@pytest.mark.parametrize(
    ("position", "sentence"),
    [
        (
            None,
            "pypi:example-framework 5.2's stated range does not cover "
            "runtime:python 3.13.0, so it neither includes nor excludes it.",
        ),
        (
            "between",
            "pypi:example-framework 5.2's stated range does not cover "
            "runtime:python 3.13.0, so it neither includes nor excludes it.",
        ),
        (
            "below",
            "runtime:python 3.13.0 is older than every version "
            "pypi:example-framework 5.2's stated range names, "
            "so that range neither includes nor excludes it.",
        ),
        (
            "above",
            "runtime:python 3.13.0 is newer than every version "
            "pypi:example-framework 5.2's stated range names, "
            "so that range neither includes nor excludes it.",
        ),
    ],
)
def test_a_range_miss_names_the_side_when_there_is_one(
    position: str | None, sentence: str
) -> None:
    summary = summarise_verdict(
        Unknown(
            reason="insufficient_evidence",
            notices=(),
            limitations=(),
            causes=(
                UnprovenClaim(
                    kind="claim_outside_range",
                    evidence_ids=("ev-1",),
                    position=position,  # pyrefly: ignore[bad-argument-type]
                ),
            ),
        ),
        PYTHON_RELATION,
    )
    assert summary == sentence


def _failed(
    target: Target, source: str, detail: str | None, *, required: bool = True
) -> SourceCheck:
    return SourceCheck(
        source=source,  # pyrefly: ignore[bad-argument-type]
        target=target,
        role="declaring" if target == FRAMEWORK else "declared_about",
        outcome="failed",
        required=required,
        detail=detail,
    )


def test_a_failed_lookup_names_each_required_source_that_failed() -> None:
    """Without the source, "a required source" leaves the caller to dig through rows."""
    summary = summarise_verdict(
        Unknown(reason="lookup_failed", notices=(), limitations=()),
        PYTHON_RELATION,
        sources=(
            _failed(PYTHON, "python_release_index", "rate_limited"),
            _failed(FRAMEWORK, "pypi_json", "timeout"),
            # Optional and successful rows never decided `lookup_failed`.
            _failed(PYTHON, "python_release_cycle", "timeout", required=False),
            SourceCheck(
                source="pypi_json", target=FRAMEWORK, role="declaring", outcome="ok"
            ),
        ),
    )
    assert summary == (
        "A required source could not be read, so pypi:example-framework 5.2 and "
        "runtime:python 3.13.0 were not evaluated."
        " The pypi_json lookup for pypi:example-framework 5.2 failed: "
        "the request timed out."
        " The python_release_index lookup for runtime:python 3.13.0 failed: "
        "the source rate-limited the request, so a later retry may succeed."
    )


@pytest.mark.parametrize(
    ("detail", "phrase"),
    [
        (None, "no failure code was recorded"),
        ("brand_new_code", "failure code brand_new_code"),
    ],
)
def test_an_unfamiliar_failure_code_is_named_rather_than_dropped(
    detail: str | None, phrase: str
) -> None:
    summary = summarise_verdict(
        Unknown(reason="lookup_failed", notices=(), limitations=()),
        PYTHON_RELATION,
        sources=(_failed(FRAMEWORK, "pypi_json", detail),),
    )
    assert summary.endswith(f"failed: {phrase}.")


def test_failed_sources_are_narrated_only_under_lookup_failed() -> None:
    """Elsewhere a failed row is optional, and its limitation already says so."""
    summary = summarise_verdict(
        Unknown(reason="evidence_not_found", notices=(), limitations=()),
        PYTHON_RELATION,
        sources=(_failed(FRAMEWORK, "pypi_json", "timeout"),),
    )
    assert "lookup for" not in summary


def test_a_failed_context_lookup_names_the_source() -> None:
    summary = summarise_context(
        ContextUnknown(reason="lookup_failed", notices=(), limitations=()),
        FRAMEWORK,
        sources=(_failed(FRAMEWORK, "pypi_json", "unexpected_status"),),
    )
    assert summary == (
        "A required source for pypi:example-framework 5.2 could not be read, "
        "so no compatibility context was collected."
        " The pypi_json lookup for pypi:example-framework 5.2 failed: "
        "the source answered with an unexpected HTTP status."
    )


@pytest.mark.parametrize(
    "reason", ["release_not_found", "lookup_failed", "evidence_not_found"]
)
def test_every_context_reason_has_a_summary(reason: str) -> None:
    summary = summarise_context(
        ContextUnknown(
            reason=reason,  # pyrefly: ignore[bad-argument-type]
            notices=(),
            limitations=(),
        ),
        FRAMEWORK,
    )
    assert summary
    assert "{" not in summary


# --------------------------------------------------------------------------------------
# Every produced summary is a template instance
# --------------------------------------------------------------------------------------


def _skeleton(summary: str) -> str:
    """Strip the values a template interpolates, leaving the sentence's fixed skeleton."""
    for value in (
        "pypi:example-framework 5.2",
        "runtime:python 3.13.0",
        "pypi:example-library 2.0",
        "requires_python",
        "requires_dist",
        'sys_platform == "win32"',
    ):
        summary = summary.replace(value, "*")
    return "".join("#" if character.isdigit() else character for character in summary)


def _template_skeletons() -> set[str]:
    return {
        _skeleton(
            template.format(
                declaring="pypi:example-framework 5.2",
                declared_about="runtime:python 3.13.0",
                subject="runtime:python 3.13.0",
                counterpart="runtime:python 3.13.0",
                target="pypi:example-framework 5.2",
                rule="requires_python",
                released_at="2024-10-07",
                eol_at="2029-10-31",
                evidence_count=0,
                constraint_count=0,
                conditional_count=0,
                skipped_count=0,
                optional_count=0,
                change_count=0,
                additional_count=0,
                expression='sys_platform == "win32"',
                lookalike="pypi:example-library 2.0",
                runtime="requires_python",
                package="requires_dist",
                registry="requires_python",
                latest="5.2",
                suggestion="requires_dist",
                expressions='sys_platform == "win32"',
                range='sys_platform == "win32"',
                marker='sys_platform == "win32"',
                clauses='sys_platform == "win32"',
                versions='sys_platform == "win32"',
                platforms='sys_platform == "win32"',
                options='sys_platform == "win32"',
                source="pypi_json",
                failure="the request timed out",
                python="3.13.0",
                platform=" on Linux x86_64",
                extras="'socks'",
                that="that extra",
                stated="os linux and cpu x64",
                project="example-library",
                line="5.2.x",
                newest="5.2",
                index="python.org",
                ranges="Requires-Python >=3.7 in 2.31.0, >=3.8 in 2.32.3",
                changes="dropped chardet",
                picked="2.1.3",
            )
        )
        for template in TEMPLATES
    }


def test_every_generated_verdict_summary_instantiates_a_pinned_template() -> None:
    skeletons = _template_skeletons()
    release_facts = ReleaseFacts(
        declaring_released_at=None,
        declared_about_released_at=None,
        declared_about_eol=EolNotApplicable(),
        declaring_yanked=None,
        declared_about_yanked=None,
    )
    for relation in (PYTHON_RELATION, REVERSED_RELATION, DIST_RELATION):
        verdict = evaluate(
            EvaluationInput(
                relation=relation,
                claims=(),
                facts=release_facts,
                lookups=(
                    SourceCheck(
                        source="pypi_json",
                        target=FRAMEWORK,
                        role="declaring",
                        outcome="ok",
                    ),
                ),
                declaring_release_found=True,
                declared_about_release_found=True,
            )
        )
        summary = summarise_verdict(verdict, relation)
        # A reversed reading appends a second template; split it back off before matching.
        head, _, tail = summary.partition(" The arguments were read in reverse:")
        assert _skeleton(head) in skeletons
        if tail:
            assert _skeleton(f" The arguments were read in reverse:{tail}") in skeletons


@pytest.mark.parametrize(
    ("detail", "rendered"),
    [
        ("os: darwin", "os darwin"),
        ("os: linux; cpu: x64; libc: musl", "os linux, cpu x64 and libc musl"),
        ("os: darwin, linux", "os darwin or linux"),
        ("os: !win32, !aix", "os other than win32 and aix"),
        ("os: linux, !android; cpu: !ia32", "os linux and cpu other than ia32"),
        ("os: linux, darwin, !darwin", "os linux"),
        ("os: darwin, !darwin", "no os it lists, since it also excludes each one"),
        ("libc: any", "Linux with any libc"),
    ],
)
def test_context_names_the_platforms_an_npm_release_installs_on(
    detail: str, rendered: str
) -> None:
    sentence = _platform_sentences(
        [
            Notice(
                code="platform_restricted",
                evidence_ids=("npm:platform",),
                detail=detail,
            )
        ]
    )
    assert sentence == (
        f" Its manifest limits installation to {rendered}; npm refuses to install it "
        "on other platforms, and skips it when it is an optional dependency."
    )
