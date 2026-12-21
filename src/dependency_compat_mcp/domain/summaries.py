"""Templated one-line summaries for both tools.

04 requires that ``summary`` never claim more than the evidence does, and 03 concedes that
no type can enforce that. The mechanism that does enforce it is this module: a summary is
selected from a closed template list by (verdict or availability, rule, direction, counts,
leading decision cause) and filled with values taken from the same result the caller
already received. There is no code path that writes a sentence.

The last selector is what keeps the summary honest about an ``unknown``. It is not a
second, independently written explanation - it is a projection of ``decision_causes``,
rendered from the *first* cause in the order fixed by
:data:`~dependency_compat_mcp.domain.diagnostics.CAUSE_KINDS`. A summary therefore cannot
name a reason the structured result does not also carry, and cannot silently pick a
different leading reason between two identical requests.

:data:`TEMPLATES` is pinned by a test. Adding a sentence therefore has to be a deliberate,
reviewed change rather than something that drifts in with a feature.

The strings stay in English: 04 assigns the final user-facing wording and language to the
MCP client, so this text is a machine-readable gloss of the structured result, not a
translation surface.
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Final, Literal, assert_never

from dependency_compat_mcp.domain import versions
from dependency_compat_mcp.domain.claims import (
    EolPublished,
    EolUnavailable,
    EolUnpublished,
    Evidence,
    SourceCheck,
    VersionConstraintEvidence,
    official_day,
    source_check_sort_key,
)
from dependency_compat_mcp.domain.context import (
    ContextAvailable,
    ContextConstraint,
    ContextOutcome,
    ContextUnknown,
    ReleaseLifecycle,
)
from dependency_compat_mcp.domain.diagnostics import (
    ConditionalClaim,
    DecisionCause,
    Notice,
    NoticeCode,
    RangeReading,
    UnprovenClaim,
    UnprovenKind,
    cause_evidence_ids,
    cause_kind,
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
    RuleName,
    UnsupportedRelation,
    comparable_classes,
)
from dependency_compat_mcp.domain.targets import (
    NPM_ENVIRONMENT_VARIABLES,
    NodeRuntimeTarget,
    NpmTarget,
    PyPITarget,
    PythonRuntimeTarget,
    RegistryClass,
    RuntimeClass,
    Target,
    TargetClass,
    classify,
    name_of,
    namespace_of,
    shares_runtime_name,
    version_of,
)
from dependency_compat_mcp.domain.wheels import stated_platform

__all__ = [
    "TEMPLATES",
    "render_target",
    "summarise_context",
    "summarise_verdict",
]

# --------------------------------------------------------------------------------------
# check_compatibility
# --------------------------------------------------------------------------------------

_SUPPORTED: Final = (
    "{declared_about} satisfies {declaring}'s {rule}, "
    "backed by {evidence_count} source(s)."
)
_UNSUPPORTED: Final = (
    "{declaring} excludes {declared_about} via {rule}, "
    "backed by {evidence_count} source(s)."
)
# Appended to a supported or unsupported summary, once per distinct range the verdict
# rests on. The range is quoted exactly as the registry published it, like a marker, so
# the sentence can never say more than the evidence: a caller sees *why* 2.0.36 is out
# (`<2.0,>=1.4.36`) without opening the evidence list.
_DECLARED_RANGE: Final = " Declared range: {expression}."
# A bare requirement (`Requires-Dist: setuptools`, npm `""`) names the package with no
# specifier. Quoting it as above would print "Declared range: ." and read as a glitch.
# It must not claim every version qualifies: pip and npm still pass over a prerelease, so
# an empty range can be the reason for `unsupported`.
_DECLARED_NO_RANGE: Final = (
    " Declared range: none; the requirement names no version specifier."
)
# Several distinct ranges, such as pandas 2.2.3's numpy requirement split by
# `python_version`: one sentence, in evidence order, instead of a run of repeated labels.
# A bare requirement among them reads as `none`.
_DECLARED_RANGES: Final = " Declared ranges: {expressions}."
# Appended after the one range an `unsupported` verdict quotes when only some of its three
# or more PEP 440 clauses reject the release: fastapi's seven pydantic clauses hide which
# one 2.1.0 fails.
_REJECTING_CLAUSES: Final = " Within that range, {declared_about} fails {clauses}."
_MIN_CLAUSES_TO_NAME: Final = 3
# One entry of `_DECLARED_RANGES` for a range that a single environment marker guards.
_GUARDED_RANGE: Final = "{range} where {marker}"
_RELEASE_NOT_FOUND: Final = (
    "No release was found for {declaring} or {declared_about}, "
    "so the pair was not evaluated."
)
# One sentence per missing side, rather than "A or B" for every case: the caller has to
# know which argument to correct, and `sources_checked` is the only other place that says.
_DECLARING_NOT_FOUND: Final = (
    "No release was found for {declaring}, so the pair was not evaluated."
)
_DECLARED_ABOUT_NOT_FOUND: Final = (
    "No release was found for {declared_about}, so the pair was not evaluated."
)
# Appended per missing release, so the caller knows whether to fix the version or the name.
_PACKAGE_NOT_FOUND: Final = " The {registry} registry has no package named {package}."
# Follows `_PACKAGE_NOT_FOUND` when an npm name with capitals is unknown but its lowercase
# spelling is registered: npm names are case-sensitive, so this is the likely typo.
_LOWERCASE_SPELLING: Final = (
    " npm package names are case-sensitive, and a package named {suggestion} exists."
)
_LATEST_RELEASE: Final = (
    " The {registry} registry lists {latest} as the latest release of {package}."
)
# `_LATEST_RELEASE` for a runtime, whose official index has no latest tag: the newest
# final release it lists stands in.
_NEWEST_RUNTIME_RELEASE: Final = (
    " {index} lists {latest} as the newest {runtime} release."
)
# Follows `_LATEST_RELEASE` when the requested version's own line has a newer release
# than nothing at all: the release beside a mistyped patch number, not the next major.
_NEWEST_IN_LINE: Final = " Its newest release in the {line} line is {newest}."
_LOOKUP_FAILED: Final = (
    "A required source could not be read, so {declaring} and {declared_about} "
    "were not evaluated."
)
_RELATION_NOT_SUPPORTED: Final = (
    "No relation rule is registered for {subject} and {counterpart} "
    "in an allowed direction."
)
# Appended to `_RELATION_NOT_SUPPORTED`: what each argument *can* be compared with, read
# from the rule table, so a caller who paired the wrong two learns the right partner.
_COMPARABLE_WITH: Final = " {target} can be compared only with {options}."
_EACH_COMPARABLE_WITH: Final = " Each can be compared only with {options}."
_CONFLICTING_EVIDENCE: Final = (
    "Explicit statements about {declared_about} disagree, "
    "so {declaring} was not judged."
)
# One per `CauseKind`, plus the two readings of a conditional claim. `insufficient_evidence`
# has no template of its own: the reason is a category, and a sentence naming the category
# rather than the cause is precisely what this list replaced.
_CONDITIONAL_ENVIRONMENT: Final = (
    "{declaring}'s requirement for {declared_about} is conditional on {expression}; "
    "the request does not state the environment it reads, so compatibility is "
    "unknown."
)
_CONDITIONAL_EXTRA: Final = (
    "{declaring}'s requirement for {declared_about} applies only when {expression} is "
    "selected; the request does not state its extras, so compatibility is unknown."
)
# Appended to a conditional lead cause: what the declaration's range says where the
# condition holds. The range is quoted verbatim; the open-ended case says only that, since
# an open range is not read as support without the release-order check.
_CONDITIONAL_RANGE_ADMITS: Final = (
    " Where it applies, its declared range {range} admits {declared_about}."
)
_CONDITIONAL_RANGE_OPEN: Final = (
    " Where it applies, its declared range {range} includes {declared_about} but has "
    "no upper bound."
)
_CONDITIONAL_RANGE_EXCLUDES: Final = (
    " Where it applies, its declared range {range} excludes {declared_about}."
)
_OPEN_UPPER_BOUND: Final = (
    "{declaring}'s {rule} has no upper bound and {declared_about} was released after it, "
    "so support for it was never stated."
)
# The ceiling rule with the ordering fact missing. It states only what was read - an open
# range, and no publication date to place the two releases against each other - because
# claiming either order here would be the server asserting something it never fetched.
_RELEASE_ORDER_UNAVAILABLE: Final = (
    "{declaring}'s {rule} has no upper bound and no publication date was available to "
    "order it against {declared_about}, so support for it was never stated."
)
_STALE_LOWER_BOUND: Final = (
    "{declared_about} had already reached end of life when {declaring} was released, "
    "so {declaring}'s {rule} never stated support for it."
)
_LIFECYCLE_UNAVAILABLE: Final = (
    "{declaring}'s {rule} has no upper bound and {declared_about}'s official support "
    "schedule could not be read, so whether it was still supported was not checked."
)
_TIER_C_ONLY: Final = (
    "{declaring} only enumerates {declared_about} in classifiers, "
    "which cannot carry a verdict on their own."
)
_CLAIM_OUTSIDE_RANGE: Final = (
    "{declaring}'s stated range does not cover {declared_about}, "
    "so it neither includes nor excludes it."
)
# The same fact as `_CLAIM_OUTSIDE_RANGE`, with the side named when the release misses
# every branch on one side. Still no exclusion: a stated floor of 18.18.0 is where the
# author's statement starts, not a statement about 18.17.0.
_CLAIM_BELOW_RANGE: Final = (
    "{declared_about} is older than every version {declaring}'s stated range names, "
    "so that range neither includes nor excludes it."
)
_CLAIM_ABOVE_RANGE: Final = (
    "{declared_about} is newer than every version {declaring}'s stated range names, "
    "so that range neither includes nor excludes it."
)
_UNCOMPARABLE_CLAIM: Final = (
    "{declaring}'s declared expression could not be compared with {declared_about} "
    "under a single version scheme."
)
_DECLARED_WITHOUT_RANGE: Final = (
    "{declaring} declares {declared_about}'s package by a URL, path, repository or tag "
    "rather than a version range, so that declaration neither admits nor excludes it."
)
# Appended when the open upper bound is the narrated cause and the registry names the
# declaring release itself as its latest: the cause's own action is then withdrawn, and
# a caller reading only the summary must not go looking for a newer release either.
_DECLARING_IS_LATEST: Final = " {declaring} is the latest release its registry lists, so no newer release states it."
_ADDITIONAL_CAUSES: Final = (
    " {additional_count} further cause(s) are listed in decision_causes."
)

# Total over `UnprovenKind`. Keyed by the domain type rather than by `str`, so a new cause
# kind with no sentence for it is a type error here rather than a KeyError at request time.
_UNPROVEN_TEMPLATES: Final[dict[UnprovenKind, str]] = {
    "open_upper_bound": _OPEN_UPPER_BOUND,
    "release_order_unavailable": _RELEASE_ORDER_UNAVAILABLE,
    "stale_lower_bound": _STALE_LOWER_BOUND,
    "lifecycle_unavailable": _LIFECYCLE_UNAVAILABLE,
    "tier_c_only": _TIER_C_ONLY,
    "claim_outside_range": _CLAIM_OUTSIDE_RANGE,
    "uncomparable_claim": _UNCOMPARABLE_CLAIM,
    "declared_without_range": _DECLARED_WITHOUT_RANGE,
}
_EVIDENCE_NOT_FOUND: Final = (
    "No source relating {declaring} to {declared_about} was found."
)
_NO_DECLARED_RELATIONSHIP: Final = (
    "{declaring} declares no relationship to {declared_about}."
)
# Appended after a verdict on `requires_python` when no published wheel fits the runtime:
# the declaration may admit it, but installing it there is not what `supported` suggests.
_NO_WHEEL_FOR_RUNTIME: Final = (
    " None of {declaring}'s wheels is built for {declared_about}{platform}, so pip would "
    "build it from the source distribution."
)
_NO_DISTRIBUTION_FOR_RUNTIME: Final = (
    " None of {declaring}'s wheels is built for {declared_about}{platform}, and no "
    "source distribution is published, so pip cannot install it there."
)
# Appended to any open answer that names `npm:node` or `pypi:python`: the caller almost
# always meant the runtime, and nothing else in the result says that namespace exists.
_RUNTIME_LOOKALIKE: Final = (
    " {lookalike} names a package, not the {runtime} runtime; to check against the "
    'runtime itself, pass namespace "runtime" with name "{runtime}".'
)
# Appended when both arguments name one package: the likely question is whether moving
# between two releases breaks anything, which no declaration this server reads can answer.
_SAME_PACKAGE: Final = (
    " Both arguments name {package}; a release declares nothing about other releases of "
    "its own package, and whether moving between two releases breaks anything is not "
    "something this check can answer."
)
# Follows `_SAME_PACKAGE` when the two releases state different runtime ranges: the one
# fact read for the pair that bears on moving between them.
_RUNTIME_REQUIREMENT_CHANGED: Final = (
    " The two releases state different {runtime} requirements: {ranges}."
)
# Follows `_SAME_PACKAGE` when the two releases' default dependencies differ; a long list
# is left to the notice rather than read out in full.
_DEPENDENCIES_CHANGED: Final = (
    " Their default dependencies differ, older to newer: {changes}."
)
# Characters of change list a summary reads out; beyond it the notice carries the list.
_DEPENDENCY_CHANGES_READ_OUT: Final = 200
_DEPENDENCIES_CHANGED_AT_LENGTH: Final = (
    " Their default dependencies differ too; the same_package_dependencies_changed "
    "notice lists each change."
)
# Appended when the subject also depends on the counterpart under an npm alias: the verdict
# is about the counterpart's own name, and without this the aliased copy looks forgotten.
_INSTALLED_UNDER_ALIAS: Final = (
    " {declaring} also installs a separate copy of {package} under an alias; the "
    "package reaches that copy only by the alias, so it does not answer this check."
)
# Appended for a release its publisher withdrew. The verdict does not move (the notice
# carries the publisher's own words), but a summary read alone must not hide it: pip skips
# a yanked release unless the version is pinned exactly, and npm warns on every install.
_YANKED: Final = (
    " {target} has been yanked from PyPI; pip installs it only when that exact version "
    "is pinned."
)
_DEPRECATED: Final = (
    " {target} is marked deprecated by its publisher, and npm warns when installing it."
)
# Appended when PyPI's index gives a compared release's whole project a PEP 792 status
# other than active: it bears on every release of the project, not on this one alone.
_PROJECT_ARCHIVED: Final = (
    " PyPI marks the {project} project as archived: its maintainers expect no further "
    "releases."
)
_PROJECT_DEPRECATED: Final = (
    " PyPI marks the {project} project as deprecated: its maintainers consider it "
    "obsolete."
)
_PROJECT_QUARANTINED: Final = (
    " PyPI has quarantined the {project} project: it holds the project unsafe and "
    "serves none of its files, so pip cannot install it."
)

# Appended when the subject ships the counterpart in its own tarball: the verdict reads the
# declared range, but npm installs the bundled copy, never a release resolved from it.
_BUNDLED: Final = (
    " {declaring} ships its own copy of {package} (bundleDependencies), so npm uses that "
    "copy rather than installing a {package} release from the registry."
)
# Appended when the release the verdict is about restricts its platforms (`os`, `cpu`,
# `libc`). `platforms` is built from the notice's detail, as for the context sentence.
_PLATFORM_RESTRICTED: Final = (
    " {declared_about} installs only on {platforms}; npm refuses it on other platforms, "
    "and skips it when it is an optional dependency."
)
# Appended after a platform sentence when the release's os, cpu or libc fields refuse the
# platform the install states. `stated` is that platform, as 'os linux and cpu x64'.
_STATED_PLATFORM_REFUSED: Final = " The stated platform, {stated}, is not one of them."
# Appended when the subject's own os, cpu or libc fields refuse the stated platform: npm
# stops on the subject before any of its requirements is installed.
_SUBJECT_PLATFORM_REFUSED: Final = (
    " {declaring} installs only on {platforms}, so npm refuses it on the stated "
    "platform, {stated}."
)
# Appended when nodejs.org publishes no official build of the Node.js release for the
# platform the npm install states.
_RUNTIME_NO_BUILD: Final = (
    " nodejs.org publishes no official build of {declared_about} for the stated "
    "platform, {stated}."
)
# Appended to `supported` when the runtime's line was already past its end of life when the
# schedule was read: the range admits it, and the caller is still planning on a line its
# maintainers no longer update.
_RUNTIME_END_OF_LIFE: Final = (
    " {declared_about}'s release line reached end of life on {eol_at}, so its "
    "maintainers no longer publish fixes for it."
)
# Appended to `unsupported` when the rejected side has a newer or older release every
# range behind the answer admits: the caller's next move is to try that release.
_NEWEST_ADMITTED: Final = (
    " The newest {package} release that {declaring}'s range admits is {newest}."
)
# Appended to `unsupported` when npm's pre-release rule is the whole reason: without it the
# answer reads as if the version number itself fell outside the range.
_PRERELEASE_EXCLUDED: Final = (
    " {declared_about} is a pre-release; its version number is within the range, but npm "
    "matches a pre-release only against a range that names a pre-release of the same "
    "major.minor.patch."
)
# Appended to `unsupported` when every cited range is a plain npm dependency: npm resolves
# it for the subject alone, so the exclusion does not stop the two being installed together.
_NESTED_COPY: Final = (
    " {declaring} lists {package} as a regular dependency rather than a peer, so npm "
    "installs a {package} release within that range for {declaring} alone, nested "
    "beside a different {package} the project uses; the two do not share one copy."
)
# Appended to `unsupported` when every cited range is an npm peer: the project's own copy
# must fit it, so the exclusion is a conflict npm stops on.
_PEER_CONFLICT: Final = (
    " {declaring} lists {package} as a peer, so it uses the project's own {package}; "
    "npm 7 and later stop the install with ERESOLVE when the project depends on "
    "{declared_about} directly, unless --legacy-peer-deps or --force is set."
)
# Appended to `unsupported` when every cited range is a Requires-Dist gate: an environment
# holds one copy of each distribution, so the exclusion is one a resolver refuses.
_RESOLUTION_CONFLICT: Final = (
    " A Python environment holds one copy of {package}, so pip and uv cannot install "
    "{declaring} together with {declared_about}; pip 20.3 and later stop with "
    "ResolutionImpossible."
)
# Appended to `unsupported` when the release's own Requires-Python excludes the runtime:
# what pip does instead is the next thing the caller needs.
_PIP_SKIPS_RELEASE: Final = (
    " pip does not install {declaring} on {declared_about}: a pinned install finds no "
    "matching distribution, and an unpinned one picks another {package} release: the "
    "newest whose Requires-Python admits it and that has a file installable there, if "
    "any."
)
# Appended after `_PIP_SKIPS_RELEASE` when the index names the release pip falls back to.
_PIP_PICKS_RELEASE: Final = " On PyPI's index now, that is {package} {picked}."
# Appended to `evidence_not_found` when the npm release has no engines.node: the manifest
# was read, and the absence itself decides what npm does.
_ENGINES_NODE_UNDECLARED: Final = (
    " {declaring} declares no engines.node range, so npm checks no Node.js version "
    "when installing it; its publisher states nothing about which versions it runs on."
)
# Appended to `no_declared_relationship` when the subject names the counterpart only in
# `peerDependenciesMeta`: "no relationship" alone would hide that the publisher mentions it.
_OPTIONAL_PEER_WITHOUT_RANGE: Final = (
    " {declaring} marks {package} as an optional peer in peerDependenciesMeta but gives "
    "it no range in peerDependencies, so npm checks no version of it."
)
_DEV_DEPENDENCY: Final = (
    " {declaring} lists {package} in devDependencies, which npm installs only when "
    "{declaring} itself is the project being installed, never for a project that "
    "depends on it, so its range there is not a requirement."
)
# Appended to `no_declared_relationship` when the stated extras rule out the only
# requirement: "no relationship" alone would hide that another extra brings it in.
_EXTRA_NOT_SELECTED: Final = (
    " {declaring} requires {package} only where {marker}; the extras this install "
    "selects do not satisfy that, so pip does not install {package} for it."
)
_ENVIRONMENT_EXCLUDED: Final = (
    " {declaring} requires {package} only where {marker}; that does not hold in the "
    "stated environment, so pip does not install {package} for it."
)
# Appended when a release's Requires-Python rules out the interpreter the caller's
# environment states: pip checks that field first, so the dependency answer is moot there.
_REQUIRES_PYTHON_EXCLUDES: Final = (
    " {target}'s Requires-Python {expression} excludes the stated Python {python}, so "
    "pip does not install {target} in that environment."
)
_EXTRA_NOT_PROVIDED: Final = (
    " {target} provides no extra named {extras}; pip warns and installs it without "
    "{that}."
)
_NO_WHEEL_FOR_ENVIRONMENT: Final = (
    " None of {target}'s wheels is built for the stated CPython {python}{platform}, so "
    "pip would build it from the source distribution there."
)
_NO_DISTRIBUTION_FOR_ENVIRONMENT: Final = (
    " None of {target}'s wheels is built for the stated CPython {python}{platform}, and "
    "no source distribution is published, so pip cannot install it there."
)
_ENGINES_NODE_MISMATCH: Final = (
    " npm warns (EBADENGINE) when installing {declaring} on {declared_about}, which its "
    "engines.node range leaves out, and refuses when engine-strict is set."
)
_COUNTERPART_DECLARES: Final = (
    " {declared_about} does declare a requirement on {declaring}; swap the two "
    "arguments to have that declaration evaluated."
)
_COUNTERPART_DECLARES_CONDITIONALLY: Final = (
    " {declared_about} does declare a requirement on {declaring}, but only where "
    "{marker} holds; swap the two arguments and state the extras or environment it "
    "reads to have that declaration evaluated."
)
_REVERSED_SUFFIX: Final = (
    " The arguments were read in reverse: the declaration comes from {declaring}."
)

# --------------------------------------------------------------------------------------
# get_compatibility_context
# --------------------------------------------------------------------------------------

_CONTEXT_AVAILABLE: Final = (
    "{target}: {constraint_count} declared constraint(s) from registry metadata."
)
# Appended to an available context for each unconditional range on a runtime. "Which
# Python/Node does this need" is the question most callers bring to this tool, and the
# constraint count alone does not answer it. The range is quoted verbatim.
_CONTEXT_RUNTIME_REQUIRES: Final = " It requires {runtime} {expression}."
_CONTEXT_RUNTIME_SUPPORTS: Final = " It states support for {runtime} {expression}."
_CONTEXT_RUNTIME_EXCLUDES: Final = " It excludes {runtime} {expression}."
# Appended to an available context so the count above is not read as all hard
# requirements: httpx 0.27.0 declares 13 constraints, 7 of them behind an extra, and vite
# 6.0.0 declares 16, 12 of them optional.
_CONTEXT_CONDITIONAL: Final = (
    " Conditional on an extra or environment marker: {conditional_count} of them."
)
# Appended when the caller states extras or an environment: the markers those settle
# against the install are no longer "conditional", and the ones that fail are requirements
# pip skips there - torch 2.5.1 on macOS skips 14 of its 24.
_CONTEXT_SKIPPED: Final = (
    " Skipped by pip in the stated install, because their marker does not hold there: "
    "{skipped_count} of them."
)
_CONTEXT_OPTIONAL: Final = (
    " Optional, so npm can leave them uninstalled: {optional_count} of them."
)
_CONTEXT_RELEASE_NOT_FOUND: Final = (
    "No release was found for {target}, so no compatibility context was collected."
)
_CONTEXT_LOOKUP_FAILED: Final = (
    "A required source for {target} could not be read, "
    "so no compatibility context was collected."
)
_CONTEXT_EVIDENCE_NOT_FOUND: Final = "No compatibility context was found for {target}."
# Appended to the context `evidence_not_found` when the release's metadata was read and
# simply declares nothing: "nothing was found" alone reads as "nothing could be read".
_CONTEXT_NPM_DECLARES_NOTHING: Final = (
    " Its npm manifest lists no dependencies, peerDependencies, optionalDependencies or "
    "engines.node range."
)
_CONTEXT_PYPI_DECLARES_NOTHING: Final = (
    " Its PyPI metadata lists no Requires-Python and no Requires-Dist."
)
# Appended when PyPI's JSON gives `requires_dist: null`. Many older releases that do have
# dependencies read this way, so without the sentence "no source was found" reads as "it
# depends on nothing" - the one conclusion the evidence does not support.
_DEPENDENCIES_UNRECORDED: Final = (
    " PyPI's metadata for {declaring} records no dependency list, so a requirement on "
    "{declared_about} is not ruled out."
)
_CONTEXT_DEPENDENCIES_UNRECORDED: Final = (
    " PyPI's metadata for {target} records no dependency list, so its package "
    "requirements may be missing here."
)
# Appended to a PyPI release's context from its `wheels_built_for_cpython*` notice.
# Platform tags are not read, so "on at least one platform" keeps the sentence from
# promising a wheel for the caller's machine.
_CONTEXT_WHEELS: Final = (
    " Its wheels are built for CPython {versions} on at least one platform; other "
    "CPython versions build it from the source distribution."
)
_CONTEXT_WHEELS_ONLY: Final = (
    " Its wheels are built for CPython {versions} on at least one platform, and no "
    "source distribution is published for other CPython versions."
)
# Appended to an npm release's context from its `platform_restricted` notice. `platforms`
# is built from the notice's detail, whose entries the adapter keeps to npm platform names.
_CONTEXT_REQUIRES_PYTHON_EXCLUDES: Final = (
    " Its Requires-Python {expression} excludes the stated Python {python}, so pip does "
    "not install it in that environment."
)
_CONTEXT_EXTRA_NOT_PROVIDED: Final = (
    " It provides no extra named {extras}; pip warns and installs it without {that}."
)
_CONTEXT_NO_WHEEL_FOR_ENVIRONMENT: Final = (
    " None of its wheels is built for the stated CPython {python}{platform}, so pip "
    "would build it from the source distribution there."
)
_CONTEXT_NO_DISTRIBUTION_FOR_ENVIRONMENT: Final = (
    " None of its wheels is built for the stated CPython {python}{platform}, and no "
    "source distribution is published, so pip cannot install it there."
)
_CONTEXT_PLATFORM: Final = (
    " Its manifest limits installation to {platforms}; npm refuses to install it on "
    "other platforms, and skips it when it is an optional dependency."
)
# Appended after either tool's `lookup_failed` sentence, once per required lookup that
# failed. `source` is the id the matching `sources_checked` row carries, so a caller can
# find that row; `failure` is a fixed phrase per stable failure code, never prose read
# from the network.
_SOURCE_FAILED: Final = " The {source} lookup for {target} failed: {failure}."

# One sentence per end-of-life case, rather than one sentence with the date left out when
# there is none. "Upstream announced no date" and "the schedule could not be read" are the
# distinction `EolUnpublished` and `EolUnavailable` exist to keep apart, and a summary that
# rendered both as a missing value would put them back together in the one field a caller
# reads first.
_CONTEXT_LIFECYCLE_EOL_PUBLISHED: Final = (
    "{target} was released on {released_at}; "
    "its release line reaches end of life on {eol_at}."
)
_CONTEXT_LIFECYCLE_EOL_PASSED: Final = (
    "{target} was released on {released_at}; "
    "its release line reached end of life on {eol_at}."
)
_CONTEXT_LIFECYCLE_EOL_UNPUBLISHED: Final = (
    "{target} was released on {released_at}; "
    "its publisher states no end-of-life date for the release line."
)
_CONTEXT_LIFECYCLE_EOL_UNAVAILABLE: Final = (
    "{target} was released on {released_at}; "
    "its official support schedule could not be read."
)

TEMPLATES: Final[tuple[str, ...]] = (
    _SUPPORTED,
    _UNSUPPORTED,
    _DECLARED_RANGE,
    _DECLARED_NO_RANGE,
    _DECLARED_RANGES,
    _GUARDED_RANGE,
    _REJECTING_CLAUSES,
    _PRERELEASE_EXCLUDED,
    _NESTED_COPY,
    _PEER_CONFLICT,
    _RESOLUTION_CONFLICT,
    _PIP_SKIPS_RELEASE,
    _PIP_PICKS_RELEASE,
    _ENGINES_NODE_UNDECLARED,
    _RELEASE_NOT_FOUND,
    _DECLARING_NOT_FOUND,
    _DECLARED_ABOUT_NOT_FOUND,
    _PACKAGE_NOT_FOUND,
    _LOWERCASE_SPELLING,
    _LATEST_RELEASE,
    _NEWEST_RUNTIME_RELEASE,
    _NEWEST_IN_LINE,
    _LOOKUP_FAILED,
    _RELATION_NOT_SUPPORTED,
    _COMPARABLE_WITH,
    _EACH_COMPARABLE_WITH,
    _CONFLICTING_EVIDENCE,
    _EVIDENCE_NOT_FOUND,
    _NO_DECLARED_RELATIONSHIP,
    _COUNTERPART_DECLARES,
    _COUNTERPART_DECLARES_CONDITIONALLY,
    _RUNTIME_LOOKALIKE,
    _SAME_PACKAGE,
    _RUNTIME_REQUIREMENT_CHANGED,
    _DEPENDENCIES_CHANGED,
    _DEPENDENCIES_CHANGED_AT_LENGTH,
    _NO_WHEEL_FOR_RUNTIME,
    _NO_DISTRIBUTION_FOR_RUNTIME,
    _INSTALLED_UNDER_ALIAS,
    _OPTIONAL_PEER_WITHOUT_RANGE,
    _DEV_DEPENDENCY,
    _EXTRA_NOT_SELECTED,
    _ENVIRONMENT_EXCLUDED,
    _REQUIRES_PYTHON_EXCLUDES,
    _EXTRA_NOT_PROVIDED,
    _NO_WHEEL_FOR_ENVIRONMENT,
    _NO_DISTRIBUTION_FOR_ENVIRONMENT,
    _ENGINES_NODE_MISMATCH,
    _BUNDLED,
    _PLATFORM_RESTRICTED,
    _STATED_PLATFORM_REFUSED,
    _SUBJECT_PLATFORM_REFUSED,
    _RUNTIME_NO_BUILD,
    _RUNTIME_END_OF_LIFE,
    _NEWEST_ADMITTED,
    _YANKED,
    _DEPRECATED,
    _PROJECT_ARCHIVED,
    _PROJECT_DEPRECATED,
    _PROJECT_QUARANTINED,
    _CONDITIONAL_ENVIRONMENT,
    _CONDITIONAL_EXTRA,
    _CONDITIONAL_RANGE_ADMITS,
    _CONDITIONAL_RANGE_OPEN,
    _CONDITIONAL_RANGE_EXCLUDES,
    _OPEN_UPPER_BOUND,
    _RELEASE_ORDER_UNAVAILABLE,
    _STALE_LOWER_BOUND,
    _LIFECYCLE_UNAVAILABLE,
    _TIER_C_ONLY,
    _CLAIM_OUTSIDE_RANGE,
    _CLAIM_BELOW_RANGE,
    _CLAIM_ABOVE_RANGE,
    _UNCOMPARABLE_CLAIM,
    _DECLARED_WITHOUT_RANGE,
    _DECLARING_IS_LATEST,
    _ADDITIONAL_CAUSES,
    _REVERSED_SUFFIX,
    _CONTEXT_AVAILABLE,
    _CONTEXT_RUNTIME_REQUIRES,
    _CONTEXT_RUNTIME_SUPPORTS,
    _CONTEXT_RUNTIME_EXCLUDES,
    _CONTEXT_CONDITIONAL,
    _CONTEXT_SKIPPED,
    _CONTEXT_OPTIONAL,
    _CONTEXT_RELEASE_NOT_FOUND,
    _CONTEXT_LOOKUP_FAILED,
    _CONTEXT_EVIDENCE_NOT_FOUND,
    _CONTEXT_NPM_DECLARES_NOTHING,
    _CONTEXT_PYPI_DECLARES_NOTHING,
    _DEPENDENCIES_UNRECORDED,
    _CONTEXT_DEPENDENCIES_UNRECORDED,
    _CONTEXT_WHEELS,
    _CONTEXT_WHEELS_ONLY,
    _CONTEXT_REQUIRES_PYTHON_EXCLUDES,
    _CONTEXT_EXTRA_NOT_PROVIDED,
    _CONTEXT_NO_WHEEL_FOR_ENVIRONMENT,
    _CONTEXT_NO_DISTRIBUTION_FOR_ENVIRONMENT,
    _CONTEXT_PLATFORM,
    _SOURCE_FAILED,
    _CONTEXT_LIFECYCLE_EOL_PUBLISHED,
    _CONTEXT_LIFECYCLE_EOL_PASSED,
    _CONTEXT_LIFECYCLE_EOL_UNPUBLISHED,
    _CONTEXT_LIFECYCLE_EOL_UNAVAILABLE,
)


_REGISTRY_LABELS: Final[dict[str, tuple[str, str]]] = {
    "pypi": ("a", "PyPI"),
    "npm": ("an", "npm"),
}


def _render_class(target_class: TargetClass, *, own: TargetClass) -> str:
    match target_class:
        case RegistryClass(namespace=namespace):
            article, label = _REGISTRY_LABELS[namespace]
            return f"{'another' if target_class == own else article} {label} release"
        case RuntimeClass(name=name):
            return f"runtime:{name}"
        case _:
            assert_never(target_class)


def _comparable_with(subject: Target, counterpart: Target) -> str:
    """Name the partners the rule table does have for each argument's kind."""

    def options(own: TargetClass) -> str:
        # Packages first: they are the partner a caller most often meant.
        partners = sorted(
            comparable_classes(own), key=lambda other: isinstance(other, RuntimeClass)
        )
        rendered = [_render_class(other, own=own) for other in partners]
        return " or ".join(rendered)

    subject_class, counterpart_class = classify(subject), classify(counterpart)
    if subject_class == counterpart_class:
        return _EACH_COMPARABLE_WITH.format(options=options(subject_class))
    return "".join(
        _COMPARABLE_WITH.format(target=render_target(target), options=options(cls))
        for target, cls in ((subject, subject_class), (counterpart, counterpart_class))
    )


# The field a rule reads, for when the evidence behind a sentence does not name one field.
# npm's rule spans several sections, so its fallback says so rather than picking one.
_RULE_FIELDS: Final[dict[RuleName, str]] = {
    "requires_python": "Requires-Python",
    "requires_dist": "Requires-Dist",
    "engines_node": "engines.node",
    "npm_dependency": "dependency declarations",
}


def _field_label(
    verdict: Verdict, relation: ResolvedRelation, evidence: Iterable[Evidence]
) -> str:
    """The metadata field a summary names: the publisher's word, not the rule's.

    Read from the evidence the sentence rests on - the verdict's for a decided answer,
    the lead cause's for an open one - so an npm peer range reads as ``peerDependencies``
    and a regular one as ``dependencies``. When that evidence names no single field, the
    rule's own field stands in.
    """
    match verdict:
        case (
            Supported(verdict_evidence_ids=ids) | Unsupported(verdict_evidence_ids=ids)
        ):
            cited = set(ids)
        case Unknown(causes=causes) if causes:
            cited = set(cause_evidence_ids(causes[0]))
        case _:
            cited = set()
    fields = {
        item.declared_in
        for item in evidence
        if isinstance(item, VersionConstraintEvidence) and item.id in cited
    }
    if len(fields) == 1 and (field := fields.pop()) is not None:
        return field
    return _RULE_FIELDS[relation.rule.name]


def render_target(target: Target) -> str:
    """``namespace:name version`` - the identity the server actually evaluated (04)."""
    return f"{namespace_of(target)}:{name_of(target)} {version_of(target)}"


# Lead causes whose evidence is the range they discuss, so quoting it shows the caller what
# fell short. `declared_without_range` is left out: its "range" is a URL or tag, and
# `uncomparable_claim` quotes an expression this server could not read as a range.
_RANGE_QUOTING_KINDS: Final[frozenset[UnprovenKind]] = frozenset(
    {
        "open_upper_bound",
        "release_order_unavailable",
        "stale_lower_bound",
        "lifecycle_unavailable",
        "claim_outside_range",
    }
)

_CONDITIONAL_RANGE_TEMPLATES: Final[dict[RangeReading, str]] = {
    "admits": _CONDITIONAL_RANGE_ADMITS,
    "admits_without_upper_bound": _CONDITIONAL_RANGE_OPEN,
    "excludes": _CONDITIONAL_RANGE_EXCLUDES,
}


def _cause_template(cause: DecisionCause) -> tuple[str, dict[str, str]]:
    """Pick the sentence for one cause, plus the values only that sentence needs."""
    match cause:
        case ConditionalClaim(condition=condition):
            template = (
                _CONDITIONAL_ENVIRONMENT
                if condition.kind == "environment_marker"
                else _CONDITIONAL_EXTRA
            )
            # The marker is quoted verbatim from the registry entry. Paraphrasing it would
            # be the one thing 04 forbids: a summary asserting more than the evidence.
            values = {"expression": condition.expression}
            reading = cause.range_reading
            expression = cause.range_expression
            if reading is not None and expression is not None and expression.strip():
                template += _CONDITIONAL_RANGE_TEMPLATES[reading]
                values["range"] = expression
            return template, values
        case UnprovenClaim(kind="claim_outside_range", position="below"):
            return _CLAIM_BELOW_RANGE, {}
        case UnprovenClaim(kind="claim_outside_range", position="above"):
            return _CLAIM_ABOVE_RANGE, {}
        case UnprovenClaim(kind=kind):
            return _UNPROVEN_TEMPLATES[kind], {}
        case _:
            assert_never(cause)


def _counterpart_pointer(verdict: Unknown) -> tuple[str, dict[str, str]]:
    """The sentence naming the counterpart's own declaration, when there is one."""
    for notice in verdict.notices:
        if notice.code == "counterpart_declares_subject":
            if notice.detail:
                return _COUNTERPART_DECLARES_CONDITIONALLY, {"marker": notice.detail}
            return _COUNTERPART_DECLARES, {}
    return "", {}


def _release_not_found_template(*, declaring_found: bool, declared_found: bool) -> str:
    if declaring_found and not declared_found:
        return _DECLARED_ABOUT_NOT_FOUND
    if declared_found and not declaring_found:
        return _DECLARING_NOT_FOUND
    # Both missing, or a caller that did not say which: the sentence names both.
    return _RELEASE_NOT_FOUND


def _unknown_template(
    verdict: Unknown,
    *,
    declaring_is_latest: bool = False,
    declaring_found: bool = False,
    declared_found: bool = False,
) -> tuple[str, dict[str, str]]:
    match verdict.reason:
        case "relation_not_supported":
            # The reason exists only for a relation that was never resolved; pairing it
            # with a resolved relation means the assembler mislabelled the result.
            raise InvariantViolation(
                "relation_not_supported cannot describe a resolved relation"
            )
        case "release_not_found":
            return _release_not_found_template(
                declaring_found=declaring_found, declared_found=declared_found
            ), {}
        case "lookup_failed":
            return _LOOKUP_FAILED, {}
        case "conflicting_evidence":
            return _CONFLICTING_EVIDENCE, {}
        case "evidence_not_found":
            pointer, values = _counterpart_pointer(verdict)
            return _EVIDENCE_NOT_FOUND + pointer, values
        case "no_declared_relationship":
            pointer, values = _counterpart_pointer(verdict)
            return _NO_DECLARED_RELATIONSHIP + pointer, values
        case "insufficient_evidence":
            if not verdict.causes:  # pragma: no cover - refused by `Unknown`
                raise InvariantViolation(
                    "insufficient_evidence reached the summariser without a cause"
                )
            lead = verdict.causes[0]
            template, values = _cause_template(lead)
            if declaring_is_latest and cause_kind(lead) == "open_upper_bound":
                template += _DECLARING_IS_LATEST
            return template, values
        case never:
            assert_never(never)


_WITHDRAWN_SIDES: Final[
    dict[NoticeCode, tuple[Literal["subject", "counterpart"], str]]
] = {
    "subject_yanked": ("subject", _YANKED),
    "counterpart_yanked": ("counterpart", _YANKED),
    "subject_deprecated": ("subject", _DEPRECATED),
    "counterpart_deprecated": ("counterpart", _DEPRECATED),
}


def _withdrawn_sentences(
    notices: Iterable[Notice], *, subject: Target, counterpart: Target | None = None
) -> str:
    """One sentence per compared release that was yanked or deprecated."""
    sentences = ""
    for notice in notices:
        withdrawn = _WITHDRAWN_SIDES.get(notice.code)
        if withdrawn is None:
            continue
        side, template = withdrawn
        target = subject if side == "subject" or counterpart is None else counterpart
        sentences += template.format(target=render_target(target))
    return sentences


_PROJECT_STATUS_SENTENCES: Final[dict[str, str]] = {
    "archived": _PROJECT_ARCHIVED,
    "deprecated": _PROJECT_DEPRECATED,
    "quarantined": _PROJECT_QUARANTINED,
}


def _project_status_sentences(
    notices: Iterable[Notice], *, subject: Target, counterpart: Target | None = None
) -> str:
    """One sentence per compared release whose project PyPI marks other than active."""
    sentences = ""
    for notice in notices:
        if notice.code == "subject_project_status":
            target = subject
        elif notice.code == "counterpart_project_status" and counterpart is not None:
            target = counterpart
        else:
            continue
        status = (notice.detail or "").split(":", 1)[0]
        template = _PROJECT_STATUS_SENTENCES.get(status)
        if template is not None:
            sentences += template.format(project=name_of(target))
    return sentences


_MISSING_RELEASE_SIDES: Final[
    dict[NoticeCode, tuple[Literal["subject", "counterpart"], bool]]
] = {
    "subject_package_not_found": ("subject", True),
    "counterpart_package_not_found": ("counterpart", True),
    "subject_version_not_found": ("subject", False),
    "counterpart_version_not_found": ("counterpart", False),
}


def _missing_release_sentences(
    notices: Iterable[Notice], *, subject: Target, counterpart: Target | None = None
) -> str:
    """One sentence per missing release whose registry entry was read."""
    sentences = ""
    for notice in notices:
        missing = _MISSING_RELEASE_SIDES.get(notice.code)
        if missing is None:
            continue
        side, package_missing = missing
        target = subject if side == "subject" or counterpart is None else counterpart
        names = {"registry": namespace_of(target), "package": name_of(target)}
        if package_missing:
            sentences += _PACKAGE_NOT_FOUND.format(**names)
            if notice.detail:
                sentences += _LOWERCASE_SPELLING.format(suggestion=notice.detail)
        elif notice.detail and isinstance(
            target, PythonRuntimeTarget | NodeRuntimeTarget
        ):
            sentences += _NEWEST_RUNTIME_RELEASE.format(
                latest=notice.detail, **_RUNTIME_INDEXES[str(name_of(target))]
            )
            sentences += _newest_in_line_sentence(notices, side=side, target=target)
        elif notice.detail:
            sentences += _LATEST_RELEASE.format(latest=notice.detail, **names)
            sentences += _newest_in_line_sentence(notices, side=side, target=target)
    return sentences


# Where each runtime's releases are listed, and the runtime's own name for it.
_RUNTIME_INDEXES: Final[dict[str, dict[str, str]]] = {
    "python": {"index": "python.org", "runtime": "Python"},
    "node": {"index": "nodejs.org", "runtime": "Node.js"},
}

_NEWEST_IN_LINE_CODES: Final[dict[Literal["subject", "counterpart"], NoticeCode]] = {
    "subject": "subject_newest_in_line",
    "counterpart": "counterpart_newest_in_line",
}


def _newest_in_line_sentence(
    notices: Iterable[Notice],
    *,
    side: Literal["subject", "counterpart"],
    target: Target,
) -> str:
    """The sentence naming the newest release in the missing version's own line."""
    for notice in notices:
        if notice.code != _NEWEST_IN_LINE_CODES[side] or not notice.detail:
            continue
        line = versions.newest_in_line((notice.detail,), target.version)
        if line is not None:
            return _NEWEST_IN_LINE.format(line=line[0], newest=line[1])
    return ""


# What each stable failure code means, in words a caller can act on. The codes are the
# ones `infra.http` and the adapters produce; one the table does not know is named as is
# rather than dropped, so a new code is never silently hidden from the summary.
_FAILURE_PHRASES: Final[dict[str, str]] = {
    "timeout": "the request timed out",
    "transport_error": "the host could not be reached",
    "rate_limited": "the source rate-limited the request, so a later retry may succeed",
    "unexpected_status": "the source answered with an unexpected HTTP status",
    "response_too_large": "the response exceeded the size limit",
    "invalid_json": "the response was not valid JSON",
    "invalid_document": "the document was not in the shape the source documents",
    "host_not_allowed": "a redirect pointed outside the allowed hosts",
    "too_many_redirects": "the request was redirected too many times",
}


def _declared_range_sentences(
    verdict_ids: Iterable[str], evidence: Iterable[Evidence]
) -> str:
    """The distinct ranges among the evidence a verdict rests on, quoted verbatim.

    When several ranges are listed, each one that a single PEP 508 marker guards is
    followed by that marker, so pandas 2.2.3's three numpy ranges say which Python each
    is for. A range written unguarded, or under more than one marker, is listed bare.
    """
    by_id = {item.id: item for item in evidence}
    markers: dict[str, set[str | None]] = {}
    for identifier in verdict_ids:
        item = by_id.get(identifier)
        if isinstance(item, VersionConstraintEvidence):
            markers.setdefault(item.expression, set()).add(item.marker)
    if not markers:
        return ""
    if len(markers) > 1:
        return _DECLARED_RANGES.format(
            expressions="; ".join(
                _listed_range(expression, guards)
                for expression, guards in markers.items()
            )
        )
    (only,) = markers
    return (
        _DECLARED_RANGE.format(expression=only) if only.strip() else _DECLARED_NO_RANGE
    )


def _rejecting_clause_sentence(
    verdict_ids: Iterable[str],
    evidence: Iterable[Evidence],
    target: Target,
    declared_about: str,
) -> str:
    """Name the clauses that reject the release, when the one quoted range has others."""
    by_id = {item.id: item for item in evidence}
    cited = {
        (item.expression, item.scheme)
        for identifier in verdict_ids
        if isinstance(item := by_id.get(identifier), VersionConstraintEvidence)
    }
    if len(cited) != 1:
        return ""
    ((expression, scheme),) = cited
    clauses = versions.rejecting_clauses(expression, scheme, target.version)
    total = versions.parse_specifier_set(expression) if scheme == "pep440" else None
    # A two-sided range like `<2.3,>=1.23.5` already reads at a glance; the sentence
    # earns its place only once there are enough clauses to hide the failing one.
    if (
        not clauses
        or total is None
        or len(total) < _MIN_CLAUSES_TO_NAME
        or len(clauses) >= len(total)
    ):
        return ""
    return _REJECTING_CLAUSES.format(
        declared_about=declared_about, clauses=" and ".join(clauses)
    )


def _listed_range(expression: str, markers: set[str | None]) -> str:
    shown = expression if expression.strip() else "none"
    match tuple(markers):
        case (str(marker),):
            return _GUARDED_RANGE.format(range=shown, marker=marker)
        case _:
            return shown


def _failure_phrase(detail: str | None) -> str:
    if detail is None:
        return "no failure code was recorded"
    return _FAILURE_PHRASES.get(detail, f"failure code {detail}")


def _failed_source_sentences(sources: Iterable[SourceCheck]) -> str:
    """One sentence per required lookup that failed, in ``sources_checked`` order."""
    failed = sorted(
        (check for check in sources if check.required and check.outcome == "failed"),
        key=source_check_sort_key,
    )
    return "".join(
        _SOURCE_FAILED.format(
            source=check.source,
            target=render_target(check.target),
            failure=_failure_phrase(check.detail),
        )
        for check in failed
    )


def _resolved_summary(
    verdict: Verdict,
    relation: ResolvedRelation,
    *,
    declaring_is_latest: bool,
    declaring_found: bool,
    declared_found: bool,
    sources: Iterable[SourceCheck],
    evidence: Iterable[Evidence],
) -> str:
    declaring = render_target(relation.declaring)
    declared_about = render_target(relation.declared_about)
    values: dict[str, object]
    match verdict:
        case Supported(verdict_evidence_ids=ids):
            template = _SUPPORTED
            values = {"evidence_count": len(ids)}
        case Unsupported(verdict_evidence_ids=ids):
            template = _UNSUPPORTED
            values = {"evidence_count": len(ids)}
        case Unknown():
            template, cause_values = _unknown_template(
                verdict,
                declaring_is_latest=declaring_is_latest,
                declaring_found=declaring_found,
                declared_found=declared_found,
            )
            values = dict(cause_values)
        case _:
            assert_never(verdict)

    summary = template.format(
        declaring=declaring,
        declared_about=declared_about,
        rule=_field_label(verdict, relation, evidence),
        **values,
    )
    if isinstance(verdict, Supported | Unsupported):
        summary += _declared_range_sentences(verdict.verdict_evidence_ids, evidence)
    if isinstance(verdict, Unsupported):
        summary += _rejecting_clause_sentence(
            verdict.verdict_evidence_ids,
            evidence,
            relation.declared_about,
            declared_about,
        )
    if (
        isinstance(verdict, Unknown)
        and verdict.reason == "insufficient_evidence"
        and verdict.causes
    ):
        lead = verdict.causes[0]
        if isinstance(lead, UnprovenClaim) and lead.kind in _RANGE_QUOTING_KINDS:
            summary += _declared_range_sentences(lead.evidence_ids, evidence)
        if len(verdict.causes) > 1:
            # The rest are not dropped, only not narrated: `decision_causes` still
            # carries every one of them, and the count says how many to go read.
            summary += _ADDITIONAL_CAUSES.format(
                additional_count=len(verdict.causes) - 1
            )
    if any(
        notice.code == "counterpart_prerelease_excluded" for notice in verdict.notices
    ):
        summary += _PRERELEASE_EXCLUDED.format(declared_about=declared_about)
    if any(notice.code == "counterpart_nested_copy" for notice in verdict.notices):
        summary += _NESTED_COPY.format(
            declaring=declaring, package=name_of(relation.declared_about)
        )
    if any(notice.code == "counterpart_peer_conflict" for notice in verdict.notices):
        summary += _PEER_CONFLICT.format(
            declaring=declaring,
            package=name_of(relation.declared_about),
            declared_about=declared_about,
        )
    if any(
        notice.code == "counterpart_resolution_conflict" for notice in verdict.notices
    ):
        summary += _RESOLUTION_CONFLICT.format(
            declaring=declaring,
            package=name_of(relation.declared_about),
            declared_about=declared_about,
        )
    if any(notice.code == "pip_skips_release" for notice in verdict.notices):
        summary += _PIP_SKIPS_RELEASE.format(
            declaring=declaring,
            package=name_of(relation.declaring),
            declared_about=declared_about,
        )
        for notice in verdict.notices:
            if notice.code == "pip_picks_release" and notice.detail:
                summary += _PIP_PICKS_RELEASE.format(
                    package=f"pypi:{name_of(relation.declaring)}",
                    picked=notice.detail,
                )
    if isinstance(verdict, Unknown) and verdict.reason == "lookup_failed":
        summary += _failed_source_sentences(sources)
    if isinstance(verdict, Unknown) and any(
        limitation.code == "dependency_metadata_unrecorded"
        for limitation in verdict.limitations
    ):
        summary += _DEPENDENCIES_UNRECORDED.format(
            declaring=declaring, declared_about=declared_about
        )
    codes = {notice.code for notice in verdict.notices}
    summary += _missing_release_sentences(
        verdict.notices, subject=relation.subject, counterpart=relation.counterpart
    )
    summary += _withdrawn_sentences(
        verdict.notices, subject=relation.subject, counterpart=relation.counterpart
    )
    summary += _project_status_sentences(
        verdict.notices, subject=relation.subject, counterpart=relation.counterpart
    )
    if "no_wheel_for_runtime" in codes:
        summary += _NO_WHEEL_FOR_RUNTIME.format(
            declaring=declaring,
            declared_about=declared_about,
            platform=_stated_platform(relation.declaring),
        )
    elif "no_distribution_for_runtime" in codes:
        summary += _NO_DISTRIBUTION_FOR_RUNTIME.format(
            declaring=declaring,
            declared_about=declared_about,
            platform=_stated_platform(relation.declaring),
        )
    if "counterpart_installed_under_alias" in codes:
        summary += _INSTALLED_UNDER_ALIAS.format(
            declaring=declaring, package=name_of(relation.declared_about)
        )
    if "counterpart_bundled" in codes:
        summary += _BUNDLED.format(
            declaring=declaring, package=name_of(relation.declared_about)
        )
    platform_detail = next(
        (
            notice.detail
            for notice in verdict.notices
            if notice.code == "counterpart_platform_restricted"
        ),
        None,
    )
    stated = _stated_npm_platform(relation.declaring)
    for notice in verdict.notices:
        if notice.code == "subject_platform_excludes_environment" and notice.detail:
            summary += _SUBJECT_PLATFORM_REFUSED.format(
                declaring=declaring,
                platforms=_render_platforms(notice.detail),
                stated=stated,
            )
    if platform_detail:
        summary += _PLATFORM_RESTRICTED.format(
            declared_about=declared_about, platforms=_render_platforms(platform_detail)
        )
        if "counterpart_platform_excludes_environment" in codes:
            summary += _STATED_PLATFORM_REFUSED.format(stated=stated)
    if "runtime_no_build_for_environment" in codes:
        summary += _RUNTIME_NO_BUILD.format(
            declared_about=declared_about, stated=stated
        )
    for notice in verdict.notices:
        if notice.code == "runtime_end_of_life" and notice.detail:
            summary += _RUNTIME_END_OF_LIFE.format(
                declared_about=declared_about, eol_at=notice.detail
            )
        if notice.code == "newest_admitted" and notice.detail:
            summary += _NEWEST_ADMITTED.format(
                package=(
                    f"{namespace_of(relation.declared_about)}:"
                    f"{name_of(relation.declared_about)}"
                ),
                declaring=declaring,
                newest=notice.detail,
            )
    if "engines_node_mismatch" in codes:
        summary += _ENGINES_NODE_MISMATCH.format(
            declaring=declaring, declared_about=declared_about
        )
    if "engines_node_undeclared" in codes:
        summary += _ENGINES_NODE_UNDECLARED.format(declaring=declaring)
    if "counterpart_optional_peer_without_range" in codes:
        summary += _OPTIONAL_PEER_WITHOUT_RANGE.format(
            declaring=declaring, package=name_of(relation.declared_about)
        )
    if "counterpart_dev_dependency" in codes:
        summary += _DEV_DEPENDENCY.format(
            declaring=declaring, package=name_of(relation.declared_about)
        )
    for notice in verdict.notices:
        template = {
            "counterpart_extra_not_selected": _EXTRA_NOT_SELECTED,
            "counterpart_environment_excluded": _ENVIRONMENT_EXCLUDED,
        }.get(notice.code)
        if template is not None:
            summary += template.format(
                declaring=declaring,
                package=name_of(relation.declared_about),
                marker=notice.detail,
            )
    python = _stated_python(relation.declaring)
    for notice in verdict.notices:
        excluded = {
            "subject_requires_python_excludes_environment": relation.declaring,
            "counterpart_requires_python_excludes_environment": relation.declared_about,
        }.get(notice.code)
        if excluded is not None and python is not None:
            summary += _REQUIRES_PYTHON_EXCLUDES.format(
                target=render_target(excluded), expression=notice.detail, python=python
            )
    for notice in verdict.notices:
        if notice.code == "subject_extra_not_provided" and notice.detail:
            summary += _EXTRA_NOT_PROVIDED.format(
                target=render_target(relation.declaring),
                **_extra_names(notice.detail),
            )
    line = _stated_python(relation.declaring, line_only=True)
    platform = _stated_platform(relation.declaring)
    for notice in verdict.notices:
        wheels = _ENVIRONMENT_WHEEL_TEMPLATES.get(notice.code)
        if wheels is None or line is None:
            continue
        template, side = wheels
        target = relation.declaring if side == "subject" else relation.declared_about
        summary += template.format(
            target=render_target(target), python=line, platform=platform
        )
    if isinstance(verdict, Unknown) and "runtime_named_as_package" in codes:
        lookalike = next(
            target
            for target in (relation.declared_about, relation.declaring)
            if shares_runtime_name(target)
        )
        summary += _RUNTIME_LOOKALIKE.format(
            lookalike=render_target(lookalike), runtime=name_of(lookalike)
        )
    if isinstance(verdict, Unknown) and "same_package" in codes:
        summary += _SAME_PACKAGE.format(package=name_of(relation.declared_about))
        for notice in verdict.notices:
            if notice.code == "same_package_runtime_requirement_changed":
                summary += _RUNTIME_REQUIREMENT_CHANGED.format(
                    runtime=(
                        "Python"
                        if isinstance(relation.declaring, PyPITarget)
                        else "Node.js"
                    ),
                    ranges=notice.detail,
                )
        for notice in verdict.notices:
            if notice.code == "same_package_dependencies_changed" and notice.detail:
                summary += (
                    _DEPENDENCIES_CHANGED.format(changes=notice.detail)
                    if len(notice.detail) <= _DEPENDENCY_CHANGES_READ_OUT
                    else _DEPENDENCIES_CHANGED_AT_LENGTH
                )
    if relation.direction == "reversed":
        # Without this the caller cannot tell that the server answered by reading the other
        # argument's declaration, which is the one mistake 04 wants surfaced.
        summary += _REVERSED_SUFFIX.format(declaring=declaring)
    return summary


def summarise_verdict(
    verdict: Verdict,
    resolution: RelationResolution,
    *,
    declaring_is_latest: bool = False,
    declaring_found: bool = False,
    declared_found: bool = False,
    sources: Iterable[SourceCheck] = (),
    evidence: Iterable[Evidence] = (),
) -> str:
    """Render the one-line summary for a ``check_compatibility`` result.

    ``declaring_is_latest`` is the registry's word, read at request time, that the
    declaring release is the newest one it lists. It only adds a sentence after an open
    upper bound; it never changes which cause is narrated or what the verdict is.

    ``declaring_found`` and ``declared_found`` say which releases were found, so that a
    ``release_not_found`` summary names the one that was not. Left at their defaults the
    sentence names both, which is never wrong, only less precise.

    ``sources`` are the lookups the verdict was computed from. Under ``lookup_failed``
    each required one that failed gets a sentence naming the source, the release and
    why; under any other reason they add nothing.

    ``evidence`` is the catalogue the response carries. A supported or unsupported
    summary quotes each distinct range among its verdict evidence; left empty, the
    summary simply names no range.
    """
    match resolution:
        case ResolvedRelation():
            return _resolved_summary(
                verdict,
                resolution,
                declaring_is_latest=declaring_is_latest,
                declaring_found=declaring_found,
                declared_found=declared_found,
                sources=sources,
                evidence=evidence,
            )
        case UnsupportedRelation(subject=subject, counterpart=counterpart):
            match verdict:
                case Unknown(reason="relation_not_supported"):
                    return _RELATION_NOT_SUPPORTED.format(
                        subject=render_target(subject),
                        counterpart=render_target(counterpart),
                    ) + _comparable_with(subject, counterpart)
                case _:
                    # No rule was found, so no verdict about the pair can be justified.
                    raise InvariantViolation(
                        "an unresolved relation can only carry relation_not_supported"
                    )
        case _:
            assert_never(resolution)


def _render_day(moment: datetime) -> str:
    """Render an official date at the precision its publisher actually stated.

    Narrowed through :func:`~dependency_compat_mcp.domain.claims.official_day`, the same
    inverse the wire field uses, so the sentence and the structured ``lifecycle`` value in
    one response can never disagree about which day it was.
    """
    return official_day(moment).isoformat()


def _lifecycle_summary(lifecycle: ReleaseLifecycle, rendered: str) -> str:
    released_at = _render_day(lifecycle.released_at)
    match lifecycle.eol:
        case EolPublished(at=at):
            # Compared by day, at the precision the date was published: an end of life
            # dated today has been reached.
            passed = lifecycle.as_of is not None and official_day(at) <= official_day(
                lifecycle.as_of
            )
            template = (
                _CONTEXT_LIFECYCLE_EOL_PASSED
                if passed
                else _CONTEXT_LIFECYCLE_EOL_PUBLISHED
            )
            return template.format(
                target=rendered, released_at=released_at, eol_at=_render_day(at)
            )
        case EolUnpublished():
            return _CONTEXT_LIFECYCLE_EOL_UNPUBLISHED.format(
                target=rendered, released_at=released_at
            )
        case EolUnavailable():
            return _CONTEXT_LIFECYCLE_EOL_UNAVAILABLE.format(
                target=rendered, released_at=released_at
            )
        case never:
            assert_never(never)


_RUNTIME_RANGE_TEMPLATES: Final[dict[str, str]] = {
    "requires": _CONTEXT_RUNTIME_REQUIRES,
    "supports": _CONTEXT_RUNTIME_SUPPORTS,
    "excludes": _CONTEXT_RUNTIME_EXCLUDES,
}


def _constraint_kind_sentences(
    constraints: Iterable[ContextConstraint], target: Target
) -> str:
    """How many of the counted constraints bind only conditionally or not at all."""
    listed = tuple(constraints)
    stated = isinstance(target, PyPITarget) and (
        target.extras is not None or target.environment is not None
    )
    # Without a stated install, a marker settles only when it names no variable at all;
    # counting those would describe an install nobody named.
    skipped = (
        sum(
            1
            for item in listed
            if item.condition is not None
            and item.condition.decidability == "always_false"
        )
        if stated
        else 0
    )
    # A marker that every environment satisfies (or none does) guards nothing a caller
    # has to decide, so only the two that depend on the caller's setup are counted.
    conditional = sum(
        1
        for item in listed
        if item.condition is not None
        and item.condition.decidability in ("environment_dependent", "extra_guarded")
    )
    optional = sum(1 for item in listed if item.optional)
    summary = ""
    if conditional:
        summary += _CONTEXT_CONDITIONAL.format(conditional_count=conditional)
    if skipped:
        summary += _CONTEXT_SKIPPED.format(skipped_count=skipped)
    if optional:
        summary += _CONTEXT_OPTIONAL.format(optional_count=optional)
    return summary


def _runtime_range_sentences(constraints: Iterable[ContextConstraint]) -> str:
    """One sentence per distinct unconditional range a release declares on a runtime.

    A conditional one (``python_version < "3.11"`` on a dependency) is about the dependency,
    never the runtime itself, and an environment-guarded runtime range would need the
    caller's environment to read, so both stay in ``constraints`` only.
    """
    seen: set[tuple[str, str, str]] = set()
    sentences = ""
    for constraint in constraints:
        counterpart = constraint.counterpart
        if (
            counterpart.namespace != "runtime"
            or constraint.condition is not None
            or not constraint.version_expression.strip()
        ):
            continue
        key = (
            constraint.relation,
            str(counterpart.name),
            constraint.version_expression,
        )
        if key in seen:
            continue
        seen.add(key)
        sentences += _RUNTIME_RANGE_TEMPLATES[constraint.relation].format(
            runtime=f"runtime:{counterpart.name}",
            expression=constraint.version_expression,
        )
    return sentences


def summarise_context(
    outcome: ContextOutcome,
    target: Target,
    *,
    sources: Iterable[SourceCheck] = (),
    declares_nothing: bool = False,
) -> str:
    """Render the one-line summary for a ``get_compatibility_context`` result.

    ``sources`` matter only under ``lookup_failed``, where each required lookup that
    failed gets a sentence naming the source and why. ``declares_nothing`` is the
    registry document's own word that every field read for constraints was empty; under
    ``evidence_not_found`` it names those fields, so "nothing found" is not "nothing read".
    """
    summary = _context_summary(
        outcome, target, sources=sources, declares_nothing=declares_nothing
    )
    if any(
        limitation.code == "dependency_metadata_unrecorded"
        for limitation in outcome.limitations
    ):
        summary += _CONTEXT_DEPENDENCIES_UNRECORDED.format(target=render_target(target))
    return (
        summary
        + _wheel_sentences(outcome.notices)
        + _context_extra_sentences(outcome.notices)
        + _context_python_sentences(outcome.notices, target)
        + _platform_sentences(outcome.notices, target)
        + _withdrawn_sentences(outcome.notices, subject=target)
        + _project_status_sentences(outcome.notices, subject=target)
    )


_WHEEL_TEMPLATES: Final[dict[NoticeCode, str]] = {
    "wheels_built_for_cpython": _CONTEXT_WHEELS,
    "wheels_built_for_cpython_only": _CONTEXT_WHEELS_ONLY,
}


def _wheel_sentences(notices: Iterable[Notice]) -> str:
    """The CPython versions a release's wheels cover, from the notice's ``detail``."""
    for notice in notices:
        template = _WHEEL_TEMPLATES.get(notice.code)
        if template is not None and notice.detail:
            return template.format(versions=_render_cpython_versions(notice.detail))
    return ""


_ENVIRONMENT_WHEEL_TEMPLATES: Final[dict[NoticeCode, tuple[str, str]]] = {
    "subject_no_wheel_for_environment": (_NO_WHEEL_FOR_ENVIRONMENT, "subject"),
    "subject_no_distribution_for_environment": (
        _NO_DISTRIBUTION_FOR_ENVIRONMENT,
        "subject",
    ),
    "counterpart_no_wheel_for_environment": (_NO_WHEEL_FOR_ENVIRONMENT, "counterpart"),
    "counterpart_no_distribution_for_environment": (
        _NO_DISTRIBUTION_FOR_ENVIRONMENT,
        "counterpart",
    ),
}


def _stated_python(target: Target, *, line_only: bool = False) -> str | None:
    """The interpreter a PyPI target's environment names, full version first, or only
    its ``major.minor`` line, which is what a wheel tag is built for."""
    if not isinstance(target, PyPITarget):
        return None
    environment = dict(target.environment or ())
    if line_only:
        return environment.get("python_version")
    return environment.get("python_full_version") or environment.get("python_version")


def _stated_platform(target: Target) -> str:
    """`` on Linux x86_64`` when a PyPI target's environment names a platform whose wheel
    tags are read, else nothing: the wheel notices then weighed that platform only."""
    if not isinstance(target, PyPITarget):
        return ""
    platform = stated_platform(dict(target.environment or ()))
    return "" if platform is None else f" on {platform.render()}"


def _extra_names(detail: str) -> dict[str, str]:
    """``socks, tls`` -> ``'socks' or 'tls'`` and the noun phrase that refers back."""
    names = [f"'{name}'" for name in detail.split(", ")]
    return {
        "extras": " or ".join(names),
        "that": "that extra" if len(names) == 1 else "those extras",
    }


def _context_extra_sentences(notices: Iterable[Notice]) -> str:
    for notice in notices:
        if notice.code == "extra_not_provided" and notice.detail:
            return _CONTEXT_EXTRA_NOT_PROVIDED.format(**_extra_names(notice.detail))
    return ""


def _context_python_sentences(notices: Iterable[Notice], target: Target) -> str:
    python = _stated_python(target)
    line = _stated_python(target, line_only=True)
    for notice in notices:
        if notice.code == "requires_python_excludes_environment" and python:
            return _CONTEXT_REQUIRES_PYTHON_EXCLUDES.format(
                expression=notice.detail, python=python
            )
        template = {
            "no_wheel_for_environment": _CONTEXT_NO_WHEEL_FOR_ENVIRONMENT,
            "no_distribution_for_environment": _CONTEXT_NO_DISTRIBUTION_FOR_ENVIRONMENT,
        }.get(notice.code)
        if template is not None and line:
            return template.format(python=line, platform=_stated_platform(target))
    return ""


def _platform_sentences(notices: Iterable[Notice], target: Target | None = None) -> str:
    """The platforms an npm release installs on, from its notice's ``detail``, and
    whether that leaves out the platform the install states."""
    notices = tuple(notices)
    for notice in notices:
        if notice.code == "platform_restricted" and notice.detail:
            sentence = _CONTEXT_PLATFORM.format(
                platforms=_render_platforms(notice.detail)
            )
            if target is not None and any(
                n.code == "platform_excludes_environment" for n in notices
            ):
                sentence += _STATED_PLATFORM_REFUSED.format(
                    stated=_stated_npm_platform(target)
                )
            return sentence
    return ""


def _stated_npm_platform(target: Target) -> str:
    """``os linux and cpu x64``: the platform an npm target's environment states."""
    if not isinstance(target, NpmTarget):
        return ""
    values = dict(target.environment or ())
    return _join(
        [f"{key} {values[key]}" for key in NPM_ENVIRONMENT_VARIABLES if key in values],
        "and",
    )


def _render_platforms(detail: str) -> str:
    """``os: darwin, linux; cpu: !ia32`` -> ``os darwin or linux and cpu other than ia32``.

    npm rejects a platform a negated entry names, and when a field lists any plain entry,
    every platform it does not list; so the plain entries a negation does not cancel say
    where it installs. ``libc: any`` still needs Linux, where npm can detect the libc.
    """
    parts: list[str] = []
    for field in detail.split("; "):
        name, _, raw = field.partition(": ")
        entries = raw.split(", ")
        excluded = [entry[1:] for entry in entries if entry.startswith("!")]
        listed = [entry for entry in entries if not entry.startswith("!")]
        # A negated entry wins over a plain one naming the same platform.
        allowed = [entry for entry in listed if entry not in excluded]
        if name == "libc" and allowed == ["any"]:
            parts.append("Linux with any libc")
        elif allowed:
            parts.append(f"{name} {_join(allowed, 'or')}")
        elif listed:
            parts.append(f"no {name} it lists, since it also excludes each one")
        else:
            parts.append(f"{name} other than {_join([e[1:] for e in entries], 'and')}")
    return _join(parts, "and")


def _join(items: list[str], word: str) -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} {word} {items[-1]}"


def _render_cpython_versions(detail: str) -> str:
    """``3.9, 3.10, 3.12+`` -> ``3.9 and 3.10, plus 3.12 and later``."""
    exact = [item for item in detail.split(", ") if not item.endswith("+")]
    floors = [item[:-1] for item in detail.split(", ") if item.endswith("+")]
    listed = (
        f"{', '.join(exact[:-1])} and {exact[-1]}" if len(exact) > 1 else "".join(exact)
    )
    if not floors:
        return listed
    open_ended = f"{floors[0]} and later"
    return f"{listed}, plus {open_ended}" if listed else open_ended


def _declares_nothing_sentence(target: Target, *, declares_nothing: bool) -> str:
    """Name the fields that came back empty, so "nothing found" is not "nothing read".

    Only on the document's own word: an npm alias of another package carries no
    constraint yet is a dependency, and an unrecorded PyPI dependency list is "missing",
    not "empty".
    """
    if not declares_nothing:
        return ""
    match namespace_of(target):
        case "npm":
            return _CONTEXT_NPM_DECLARES_NOTHING
        case "pypi":
            return _CONTEXT_PYPI_DECLARES_NOTHING
        case _:
            return ""


def _context_summary(
    outcome: ContextOutcome,
    target: Target,
    *,
    sources: Iterable[SourceCheck],
    declares_nothing: bool,
) -> str:
    rendered = render_target(target)
    match outcome:
        case ContextAvailable(constraints=constraints, lifecycle=lifecycle):
            # Constraints first: a release that declares any is being asked what it
            # declares, and only a runtime - which declares nothing - reaches the second
            # branch. Ordering rather than an either/or check, because the sum type is
            # what makes the pair exclusive and this function does not re-litigate it.
            if constraints:
                return (
                    _CONTEXT_AVAILABLE.format(
                        target=rendered, constraint_count=len(constraints)
                    )
                    + _runtime_range_sentences(constraints)
                    + _constraint_kind_sentences(constraints, target)
                )
            if lifecycle is None:  # pragma: no cover - forbidden by ContextAvailable
                raise InvariantViolation(
                    "an available context must carry a constraint or a lifecycle"
                )
            return _lifecycle_summary(lifecycle, rendered)
        case ContextUnknown(reason=reason, notices=notices):
            match reason:
                case "release_not_found":
                    return _CONTEXT_RELEASE_NOT_FOUND.format(
                        target=rendered
                    ) + _missing_release_sentences(notices, subject=target)
                case "lookup_failed":
                    return _CONTEXT_LOOKUP_FAILED.format(
                        target=rendered
                    ) + _failed_source_sentences(sources)
                case "evidence_not_found":
                    return _CONTEXT_EVIDENCE_NOT_FOUND.format(
                        target=rendered
                    ) + _declares_nothing_sentence(
                        target, declares_nothing=declares_nothing
                    )
                case never:
                    assert_never(never)
        case _:
            assert_never(outcome)
