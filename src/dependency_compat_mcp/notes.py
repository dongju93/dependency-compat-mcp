"""Notices on a decided verdict: what an installer does with the declaration behind it.

``evaluate`` decides from the claims alone. What follows here never moves that decision;
it reads the same release documents again to say why an answer that is correct can still
surprise the caller - npm nests a second copy, pip skips the release, the counterpart
declares the edge the subject does not. Every function takes the documents rather than
the service's lookup records, so this module does no I/O and needs nothing but the
parsed metadata.
"""

from dataclasses import replace
from typing import Final, Literal

from dependency_compat_mcp.adapters.protocol import (
    PlatformRestriction,
    ProjectStatus,
    ReleaseDocument,
    select_claims,
)
from dependency_compat_mcp.adapters.pypi import (
    project_page_url,
)
from dependency_compat_mcp.adapters.runtimes import NODE_RELEASE_INDEX_URL
from dependency_compat_mcp.domain import npm_platform, versions
from dependency_compat_mcp.domain.claims import (
    CompatibilityStatement,
    Evidence,
    EvidenceId,
    Fetched,
    InstallationGate,
    NarrativeEvidence,
    VersionConstraintEvidence,
    analyse_marker,
    settle_marker,
)
from dependency_compat_mcp.domain.diagnostics import (
    Notice,
    NoticeCode,
    sorted_notices,
)
from dependency_compat_mcp.domain.evaluate import (
    Supported,
    Unknown,
    Unsupported,
    Verdict,
)
from dependency_compat_mcp.domain.node_builds import (
    NodeBuilds,
    has_build,
    render_builds,
)
from dependency_compat_mcp.domain.relations import (
    ResolvedRelation,
)
from dependency_compat_mcp.domain.targets import (
    CanonicalName,
    NodeRuntimeTarget,
    NpmTarget,
    PyPITarget,
    PythonRuntimeTarget,
    Target,
    TargetId,
    name_of,
    shares_runtime_name,
)
from dependency_compat_mcp.domain.wheels import (
    StatedPlatform,
    cpython_coverage,
    fits_cpython,
    stated_platform,
)

__all__ = [
    "NODE_RUNTIME",
    "annotate",
    "environment_wheel_notice",
    "extras_notice",
    "looks_for_reverse_declaration",
    "platform_environment_notice",
    "project_status_notice",
    "requires_python_notice",
    "wheel_coverage_notice",
]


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


# The runtime each registry's releases state a range for, and the field it is read from.
_RUNTIME_REQUIREMENTS: Final[dict[type, tuple[TargetId, str]]] = {
    PyPITarget: (
        TargetId(namespace="runtime", name=CanonicalName("python")),
        "Requires-Python",
    ),
    NpmTarget: (
        TargetId(namespace="runtime", name=CanonicalName("node")),
        "engines.node",
    ),
}


def _note_runtime_requirement_change(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring: ReleaseDocument | None,
    declared: ReleaseDocument | None,
) -> Verdict:
    """Name the runtime range each release states when two releases of one package differ.

    ``same_package`` says the pair has no answer, which is right, but the caller asking it
    usually wants to move between the two releases, and one fact the server already read
    bears on that directly: requests 2.32.3 states ``Requires-Python >=3.8`` where 2.31.0
    stated ``>=3.7``. The ranges are quoted as each release states them, older release
    first, with ``none`` for a release that states none; ranges guarded by a marker are
    left out, since which one applies depends on an environment the pair does not name.
    Nothing is said when both releases state the same range.
    """
    if (
        declaring is None
        or declared is None
        or not any(notice.code == "same_package" for notice in verdict.notices)
        or not isinstance(relation.declaring, PyPITarget | NpmTarget)
    ):
        return verdict
    runtime, field = _RUNTIME_REQUIREMENTS[type(relation.declaring)]

    def stated(document: ReleaseDocument) -> str:
        ranges = dict.fromkeys(
            claim.expression
            for claim in document.claims
            if isinstance(claim, InstallationGate | CompatibilityStatement)
            and claim.declared_about == runtime
            and (not isinstance(claim, InstallationGate) or claim.condition is None)
        )
        return " and ".join(ranges) if ranges else "none"

    (older, older_doc), (newer, newer_doc) = (
        ((relation.declared_about, declared), (relation.declaring, declaring))
        if versions.precedes(
            relation.declared_about.version, relation.declaring.version
        )
        else ((relation.declaring, declaring), (relation.declared_about, declared))
    )
    before, after = stated(older_doc), stated(newer_doc)
    if before == after:
        return verdict
    detail = f"{field} {before} in {older.version}, {after} in {newer.version}"
    return _with_notice(
        verdict, Notice(code="same_package_runtime_requirement_changed", detail=detail)
    )


def _note_dependency_change(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring: ReleaseDocument | None,
    declared: ReleaseDocument | None,
) -> Verdict:
    """Name how two releases of one package differ in what every install pulls in.

    Beside the runtime range, the other fact on hand for a caller moving between two
    releases is their dependency list: pydantic 2 adds pydantic-core, express 5 drops a
    dozen packages. Only declarations every default install applies are compared - no
    marker, no extra, no optional npm peer or optional dependency, but npm aliases -
    since whether a guarded one applies depends on an install the pair does not name. Ranges are
    quoted as each release states them, older release first, and a release whose list
    PyPI did not record is never read as having none.
    """
    if (
        declaring is None
        or declared is None
        or not declaring.dependencies_recorded
        or not declared.dependencies_recorded
        or not any(notice.code == "same_package" for notice in verdict.notices)
        or not isinstance(relation.declaring, PyPITarget | NpmTarget)
    ):
        return verdict

    def required(document: ReleaseDocument) -> dict[str, str]:
        ranges: dict[str, dict[str, None]] = {}
        for claim in document.claims:
            if (
                isinstance(claim, InstallationGate)
                and claim.declared_about.namespace != "runtime"
                and not claim.optional_peer
                and not claim.optional_dependency
                # The marker as published, not as the caller's extras or environment
                # settled it: a choice of install is not a change between releases.
                and (
                    claim.condition is None
                    or analyse_marker(claim.condition.expression).decidability
                    == "always_true"
                )
            ):
                ranges.setdefault(str(claim.declared_about.name), {})[
                    claim.expression or "any version"
                ] = None
        # An npm alias installs another package under its own name on every default
        # install; the adapter keeps it out of `claims`, so it is read from here.
        for aliased in document.aliases:
            ranges.setdefault(aliased.alias, {})[
                f"npm:{aliased.package}@{aliased.expression or '*'}"
            ] = None
        return {name: " and ".join(found) for name, found in ranges.items()}

    older_doc, newer_doc = (
        (declared, declaring)
        if versions.precedes(
            relation.declared_about.version, relation.declaring.version
        )
        else (declaring, declared)
    )
    before, after = required(older_doc), required(newer_doc)
    # One self-labelled item per package, joined by `; `: a PEP 440 range carries
    # commas of its own, so a comma could not tell two items apart.
    parts = [
        *(
            f"added {name} {after[name]}"
            for name in sorted(after.keys() - before.keys())
        ),
        *(f"dropped {name}" for name in sorted(before.keys() - after.keys())),
        *(
            f"changed {name} {before[name]} to {after[name]}"
            for name in sorted(before.keys() & after.keys())
            if before[name] != after[name]
        ),
    ]
    if not parts:
        return verdict
    return _with_notice(
        verdict,
        Notice(code="same_package_dependencies_changed", detail="; ".join(parts)),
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


_REQUIRES_PYTHON_ID: Final[EvidenceId] = "pypi:requires_python"


def _excluding_requires_python(
    document: ReleaseDocument | None, environment: tuple[tuple[str, str], ...] | None
) -> tuple[str, Evidence] | None:
    """The release's Requires-Python and its evidence, when it rules out the stated
    interpreter. pip checks that field before anything else, so such a release is not
    installed in that environment whatever its dependencies say."""
    if document is None or not environment:
        return None
    gate = next(
        (
            claim
            for claim in document.claims
            if isinstance(claim, InstallationGate)
            and claim.evidence_id == _REQUIRES_PYTHON_ID
        ),
        None,
    )
    if gate is None or not versions.excludes_stated_python(
        gate.expression, dict(environment)
    ):
        return None
    evidence = next(
        (item for item in document.evidence if item.id == _REQUIRES_PYTHON_ID), None
    )
    if evidence is None:
        return None
    return gate.expression, evidence


_ENVIRONMENT_WHEEL_CODES: Final[dict[tuple[str, bool], NoticeCode]] = {
    ("subject", True): "subject_no_wheel_for_environment",
    ("subject", False): "subject_no_distribution_for_environment",
    ("counterpart", True): "counterpart_no_wheel_for_environment",
    ("counterpart", False): "counterpart_no_distribution_for_environment",
}


def _stated_cpython_line(
    environment: tuple[tuple[str, str], ...] | None,
) -> tuple[int, int] | None:
    """The CPython line an install environment names, if it names CPython at all."""
    values = dict(environment or ())
    # PEP 508 names the interpreter twice; either one naming another implementation
    # (PyPy, GraalPy) means CPython wheel tags say nothing about it.
    if (
        values.get("implementation_name", "cpython") != "cpython"
        or values.get("platform_python_implementation", "CPython") != "CPython"
    ):
        return None
    line = values.get("python_version")
    if line is None:
        return None
    major, _, minor = line.partition(".")
    if not (major.isdigit() and minor.isdigit()):
        return None
    return int(major), int(minor)


def _note_environment_wheels(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring: ReleaseDocument | None,
    declared: ReleaseDocument | None,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when a release in a PyPI pair ships no wheel for the stated CPython.

    The pair's answer is about Requires-Dist; whether pip can install each release in the
    caller's interpreter without a compiler is what its wheels say. numpy 1.26.4 ships
    wheels for CPython 3.9-3.12 only, so ``{"python_version": "3.13"}`` makes pip build it
    from source. When the environment also names a platform (``sys_platform`` or
    ``platform_system``, and ``platform_machine``), only wheels for that platform count:
    triton 3.1.0 ships Linux wheels only and no source distribution, so on macOS pip has
    nothing to install. A release whose Requires-Python already rules the interpreter out
    is left to that notice, and a counterpart the subject's marker or extras leave out of
    the install is skipped: its wheels are moot there.
    """
    subject = relation.declaring
    if not isinstance(subject, PyPITarget) or not isinstance(
        relation.declared_about, PyPITarget
    ):
        return verdict, ()
    line = _stated_cpython_line(subject.environment)
    if line is None:
        return verdict, ()
    major, minor = line
    platform = stated_platform(dict(subject.environment or ()))
    where = f"CPython {major}.{minor}" + (
        "" if platform is None else f" on {platform.render()}"
    )
    added: list[Evidence] = []
    for target, document, side in (
        (subject, declaring, "subject"),
        (relation.declared_about, declared, "counterpart"),
    ):
        if (
            document is None
            or (side == "counterpart" and _counterpart_left_out(verdict))
            or _excluding_requires_python(document, subject.environment)
        ):
            continue
        builds_from_source = _wheel_gap(document, major, minor, platform)
        if builds_from_source is None:
            continue
        fallback = (
            "pip would have to build it from the source distribution."
            if builds_from_source
            else "no source distribution is published either, so pip has nothing to "
            "install."
        )
        evidence = _wheels_evidence(
            document,
            target,
            f"None of the wheels {target.name} {target.version} publishes is built "
            f"for {where}; {fallback}",
        )
        if evidence is None:
            continue
        evidence = replace(evidence, id=f"pypi:wheels:{side}")
        code = _ENVIRONMENT_WHEEL_CODES[side, builds_from_source]
        added.append(evidence)
        verdict = _with_notice(verdict, Notice(code=code, evidence_ids=(evidence.id,)))
    return verdict, tuple(added)


def requires_python_notice(target: Target, document: ReleaseDocument) -> Notice | None:
    """For ``get_compatibility_context``: the release's own Requires-Python excludes the
    interpreter its stated environment names. The evidence is already in the document."""
    if not isinstance(target, PyPITarget):
        return None
    found = _excluding_requires_python(document, target.environment)
    if found is None:
        return None
    expression, evidence = found
    return Notice(
        code="requires_python_excludes_environment",
        evidence_ids=(evidence.id,),
        detail=expression,
    )


def _counterpart_left_out(verdict: Verdict) -> bool:
    """Whether a notice already says pip does not install the counterpart for this
    install at all; what its own files or Requires-Python say is then moot."""
    return any(
        notice.code
        in {"counterpart_environment_excluded", "counterpart_extra_not_selected"}
        for notice in verdict.notices
    )


def _note_requires_python_environment(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring: ReleaseDocument | None,
    declared: ReleaseDocument | None,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when a release's Requires-Python rules out the stated interpreter.

    black 24.10.0 declares ``Requires-Python: >=3.9``; asked with
    ``{"python_version": "3.8"}``, its requirement on tomli is answered, but pip would
    never install black there. The same holds for the counterpart: pandas 2.2.3 with
    numpy 2.2.0 on 3.9 is ``supported`` by pandas's range, yet numpy 2.2.0 requires
    ``>=3.10``. Only PyPI pairs read it; against a Python runtime the runtime is the
    interpreter and Requires-Python is the very gate being judged. A counterpart the
    subject's marker or extras leave out of the install is skipped.
    """
    subject = relation.declaring
    if not isinstance(subject, PyPITarget) or not isinstance(
        relation.declared_about, PyPITarget
    ):
        return verdict, ()
    added: list[Evidence] = []
    for code, document, renamed in (
        ("subject_requires_python_excludes_environment", declaring, False),
        ("counterpart_requires_python_excludes_environment", declared, True),
    ):
        if renamed and _counterpart_left_out(verdict):
            continue
        found = _excluding_requires_python(document, subject.environment)
        if found is None:
            continue
        expression, evidence = found
        if renamed:
            # Both documents name the field `pypi:requires_python`; the catalogue needs
            # one id per entry, so the counterpart's copy is renamed.
            evidence = replace(evidence, id=f"{_REQUIRES_PYTHON_ID}:counterpart")
            added.append(evidence)
        verdict = _with_notice(
            verdict,
            Notice(code=code, evidence_ids=(evidence.id,), detail=expression),
        )
    return verdict, tuple(added)


def wheel_coverage_notice(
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


def _unprovided_extras(
    target: Target, document: ReleaseDocument | None
) -> tuple[str, Evidence] | None:
    """The selected extras the release does not provide, and the evidence for it."""
    if (
        document is None
        or not isinstance(target, PyPITarget)
        or not target.extras
        or document.provided_extras is None
        or document.files_retrieved_at is None
    ):
        return None
    missing = sorted(
        extra.value
        for extra in target.extras
        if extra.value not in document.provided_extras
    )
    if not missing:
        return None
    provided = ", ".join(sorted(document.provided_extras)) or "none"
    detail = ", ".join(missing)
    evidence = NarrativeEvidence(
        id="pypi:provides_extra",
        tier="A",
        source_type="registry_metadata",
        title=f"Release metadata for {target.name} {target.version}",
        url=project_page_url(target),
        substantiates=(
            f"{target.name} {target.version} provides the extras {provided} "
            f"(Provides-Extra and the extras its Requires-Dist markers name); it does "
            f"not provide {detail}."
        ),
        provenance=Fetched(retrieved_at=document.files_retrieved_at),
    )
    return detail, evidence


def extras_notice(
    target: Target, document: ReleaseDocument
) -> tuple[Notice | None, tuple[Evidence, ...]]:
    """For ``get_compatibility_context``: an extra the caller selected that the release
    does not provide. pip warns about it and installs the release without it."""
    found = _unprovided_extras(target, document)
    if found is None:
        return None, ()
    detail, evidence = found
    return Notice(
        code="extra_not_provided", evidence_ids=(evidence.id,), detail=detail
    ), (evidence,)


def _note_unprovided_extras(
    verdict: Verdict, relation: ResolvedRelation, document: ReleaseDocument | None
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the declaring release does not provide an extra the caller selected.

    ``fastapi[standrad]`` is a typo pip only warns about ("does not provide the extra")
    before installing fastapi without it, so a requirement behind ``extra ==
    "standard"`` is quietly left out - the answer is right for that install, which is
    not the install the caller meant.
    """
    found = _unprovided_extras(relation.declaring, document)
    if found is None:
        return verdict, ()
    detail, evidence = found
    notice = Notice(
        code="subject_extra_not_provided", evidence_ids=(evidence.id,), detail=detail
    )
    return _with_notice(verdict, notice), (evidence,)


def environment_wheel_notice(
    target: Target, document: ReleaseDocument
) -> tuple[Notice | None, tuple[Evidence, ...]]:
    """For ``get_compatibility_context``: no wheel fits the CPython, and the platform if
    named, that the release's stated install environment names.

    The same test as the PyPI pair's environment notice, for one release: vllm
    0.6.3.post1 on ``{"python_version": "3.12", "sys_platform": "darwin"}`` ships only
    Linux wheels, so pip builds it from source. A release whose Requires-Python rules
    the interpreter out is left to that notice.
    """
    if not isinstance(target, PyPITarget):
        return None, ()
    line = _stated_cpython_line(target.environment)
    if line is None or _excluding_requires_python(document, target.environment):
        return None, ()
    major, minor = line
    platform = stated_platform(dict(target.environment or ()))
    builds_from_source = _wheel_gap(document, major, minor, platform)
    if builds_from_source is None:
        return None, ()
    where = f"CPython {major}.{minor}" + (
        "" if platform is None else f" on {platform.render()}"
    )
    fallback = (
        "pip would have to build it from the source distribution."
        if builds_from_source
        else "no source distribution is published either, so pip has nothing to "
        "install."
    )
    evidence = _wheels_evidence(
        document,
        target,
        f"None of the wheels {target.name} {target.version} publishes is built for "
        f"{where}; {fallback}",
    )
    if evidence is None:
        return None, ()
    # The coverage notice cites the same file list under `pypi:wheels`; this reading of
    # it says something else, so it gets an id of its own.
    evidence = replace(evidence, id="pypi:wheels:environment")
    code: NoticeCode = (
        "no_wheel_for_environment"
        if builds_from_source
        else "no_distribution_for_environment"
    )
    return Notice(code=code, evidence_ids=(evidence.id,)), (evidence,)


def _wheel_gap(
    document: ReleaseDocument,
    major: int,
    minor: int,
    platform: StatedPlatform | None = None,
) -> bool | None:
    """Whether pip falls back to the source distribution on CPython ``major.minor``, on
    ``platform`` when one is given.

    ``None`` when a wheel fits, or when the release ships no wheel at all (a pure source
    release builds from source everywhere, which is no gap at this version). ``True``
    when a source distribution backs the missing wheel, ``False`` when nothing does.
    Yanked files follow pip's rule for an exact pin: skipped while a live file fits.
    """
    if not (document.wheel_tags or document.yanked_wheel_tags):
        return None
    if fits_cpython(document.wheel_tags, major, minor, platform):
        return None
    if not document.has_sdist and fits_cpython(
        document.yanked_wheel_tags, major, minor, platform
    ):
        return None
    return document.has_sdist or document.has_yanked_sdist


def _note_wheel_coverage(
    verdict: Verdict, relation: ResolvedRelation, document: ReleaseDocument | None
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when no published wheel can be installed on the runtime being asked about.

    ``requires_python`` admitting CPython 3.13 is the release's declaration; whether pip
    can install it there without a compiler depends on the wheels it actually ships.
    numpy 1.26.4 declares ``>=3.9`` and publishes none for 3.13. The verdict stays about
    the declaration, so only a notice is added, with the file listing as its evidence, and
    only to an answer that weighed the declaration: an exclusion makes the wheels moot, and
    a missing or unreadable release leaves nothing to add them to. A
    release that ships no wheel at all (a pure source release) is left alone: building
    from source is then its only path on every version, not a gap at this one. When the
    PyPI side's environment names a platform, only wheels for that platform count, as in
    the PyPI pair's environment notice.

    Yanked files follow pip's rule for an exact pin: they are skipped while any file that
    fits the interpreter is not yanked, and used when every such file is. So a live source
    distribution outranks a yanked wheel, and a yanked wheel that fits is still installable
    when nothing live fits.
    """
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
    declaring = relation.declaring
    platform = stated_platform(dict(declaring.environment or ()))
    builds_from_source = _wheel_gap(document, major, minor, platform)
    if builds_from_source is None:
        return verdict, ()
    fallback = (
        "pip would have to build it from the source distribution."
        if builds_from_source
        else "no source distribution is published either, so pip has nothing to install."
    )
    evidence = _wheels_evidence(
        document,
        declaring,
        f"None of the wheels {declaring.name} {declaring.version} publishes is built "
        f"for CPython {major}.{minor}"
        f"{'' if platform is None else f' on {platform.render()}'}; {fallback}",
    )
    if evidence is None or any(item.id == evidence.id for item in document.evidence):
        return verdict, ()
    code: NoticeCode = (
        "no_wheel_for_runtime" if builds_from_source else "no_distribution_for_runtime"
    )
    notice = Notice(code=code, evidence_ids=(evidence.id,))
    return _with_notice(verdict, notice), (evidence,)


def _note_aliased_copy(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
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
        _with_notice(verdict, notice),
        evidence,
    )


def _note_bundled_copy(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the subject ships its own copy of the counterpart.

    npm 10.9.0 bundles ``semver``, so installing npm never resolves its ``^7.6.3`` range
    against the registry: the copy packed at publish time is what runs. The range is still
    the publisher's own statement and the verdict stands on it; the notice tells the caller
    that another semver release would not be the one npm uses.
    """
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
        _with_notice(verdict, notice),
        evidence,
    )


def _note_platform_restriction(
    verdict: Verdict, document: ReleaseDocument | None
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the release the verdict is about installs on some platforms only.

    esbuild 0.24.0 requires ``@esbuild/linux-x64`` at ``0.24.0`` as an optional
    dependency, and the verdict says the version fits. It does not say that npm installs
    that package on Linux x64 alone, refusing it elsewhere or skipping it when optional,
    which the package's own ``os`` and ``cpu`` fields state. The verdict stands.
    """
    if document is None or document.platform is None:
        return verdict, ()
    platform = document.platform
    notice = Notice(
        code="counterpart_platform_restricted",
        evidence_ids=(platform.evidence.id,),
        detail=platform.render(),
    )
    return (
        _with_notice(verdict, notice),
        (platform.evidence,),
    )


def _refusing_platform(
    document: ReleaseDocument | None, target: Target
) -> PlatformRestriction | None:
    """The release's own os, cpu and libc fields, when they refuse the platform an npm
    target's environment states as npm-install-checks would; otherwise ``None``."""
    if (
        document is None
        or document.platform is None
        or not isinstance(target, NpmTarget)
        or not target.environment
    ):
        return None
    platform = document.platform
    fit = npm_platform.fit(
        platform.os, platform.cpu, platform.libc, dict(target.environment)
    )
    return platform if fit == "refused" else None


def platform_environment_notice(
    target: Target, document: ReleaseDocument
) -> Notice | None:
    """For ``get_compatibility_context``: npm refuses the release on the stated platform.

    fsevents 2.3.3 lists ``"os": ["darwin"]``; asked with ``{"os": "linux"}``, npm stops
    with ``EBADPLATFORM``. The evidence is the release's own platform fields, which the
    ``platform_restricted`` notice beside it already cites.
    """
    platform = _refusing_platform(document, target)
    if platform is None:
        return None
    return Notice(
        code="platform_excludes_environment",
        evidence_ids=(platform.evidence.id,),
        detail=platform.render(),
    )


def _note_platform_environment(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring: ReleaseDocument | None,
    declared: ReleaseDocument | None,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when either npm release refuses the platform the install states.

    esbuild 0.24.0 needs ``@esbuild/linux-x64`` 0.24.0, which lists ``os: linux`` and
    ``cpu: x64``; with ``{"os": "darwin"}`` npm skips that optional dependency. fsevents
    2.3.3 itself lists ``os: darwin``, so with ``{"os": "linux"}`` npm refuses the subject
    before its requirements matter. Only the declaring side's environment is read, as for
    PyPI. The verdict stands: it answers the declaration, and the notice says where npm
    never gets to use it.
    """
    subject = relation.declaring
    added: list[Evidence] = []
    platform = _refusing_platform(declaring, subject)
    if platform is not None:
        # The counterpart's platform fields carry the same id; the catalogue needs one
        # id per entry, so the subject's copy is renamed.
        evidence = replace(platform.evidence, id="npm:platform:subject")
        added.append(evidence)
        verdict = _with_notice(
            verdict,
            Notice(
                code="subject_platform_excludes_environment",
                evidence_ids=(evidence.id,),
                detail=platform.render(),
            ),
        )
    platform = _refusing_platform(declared, subject)
    if platform is not None:
        verdict = _with_notice(
            verdict,
            Notice(
                code="counterpart_platform_excludes_environment",
                evidence_ids=(platform.evidence.id,),
                detail=platform.render(),
            ),
        )
    return verdict, tuple(added)


def project_status_notice(
    target: Target,
    status: ProjectStatus | None,
    side: Literal["subject", "counterpart"],
) -> tuple[Notice, Evidence] | None:
    """Say so when PyPI's index marks ``target``'s whole project other than active.

    PEP 792 lets maintainers mark a project archived (no further releases expected) or
    deprecated (obsolete), and lets PyPI quarantine one it holds unsafe, which also stops
    the index serving its files. aioredis and typed-ast are archived: no release will be
    published for a newer Python. None of this moves a verdict about one release.
    """
    if status is None or status.status == "active":
        return None
    detail = status.status
    if status.reason:
        detail += f": {status.reason}"
    evidence = NarrativeEvidence(
        id=f"pypi:project_status:{side}",
        tier="A",
        source_type="registry_metadata",
        title=f"PyPI index page for {target.name}",
        url=status.url,
        substantiates=(
            f"PyPI's index marks the project {target.name} as {status.status} "
            "(PEP 792 project status)."
        ),
        provenance=Fetched(retrieved_at=status.retrieved_at),
    )
    code: NoticeCode = (
        "subject_project_status" if side == "subject" else "counterpart_project_status"
    )
    return Notice(code=code, evidence_ids=(evidence.id,), detail=detail), evidence


def _note_runtime_build(
    verdict: Verdict, relation: ResolvedRelation, builds: NodeBuilds | None
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when nodejs.org publishes no official build of the Node.js release for the
    platform the npm install states.

    Node.js 15.14.0 lists no ``osx-arm64`` file, so with ``{"os": "darwin", "cpu":
    "arm64"}`` there is no official binary to run it natively: it has to be built from
    source or run under Rosetta. ``engines.node`` cannot say that, and the verdict, which
    answers the declaration, stands.
    """
    subject, runtime = relation.declaring, relation.declared_about
    if (
        builds is None
        or not isinstance(subject, NpmTarget)
        or not isinstance(runtime, NodeRuntimeTarget)
        or subject.environment is None
        or has_build(builds.files, dict(subject.environment)) is not False
    ):
        return verdict, ()
    published = render_builds(builds.files)
    evidence = NarrativeEvidence(
        id="node:builds",
        tier="A",
        source_type="official_release_index",
        title="Node.js release index",
        url=NODE_RELEASE_INDEX_URL,
        substantiates=(
            f"The Node.js release index lists official builds of Node.js "
            f"{builds.version} for {published}."
        ),
        provenance=Fetched(retrieved_at=builds.retrieved_at),
    )
    notice = Notice(
        code="runtime_no_build_for_environment",
        evidence_ids=(evidence.id,),
        detail=published,
    )
    return _with_notice(verdict, notice), (evidence,)


def _note_prerelease_exclusion(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
) -> Verdict:
    """Say so when npm's pre-release rule is the only thing that rejects the counterpart.

    ``>=1.0.0`` rejects ``2.0.0-beta.1``: npm matches a pre-release only against a range
    naming a pre-release of the same ``[major, minor, patch]``. The verdict stays
    ``unsupported``, because that is what npm does, but without the notice the answer
    reads as if the version number itself were out of range. The notice is added only
    when every range the verdict cites would admit the release once pre-releases are
    included; a range that rejects the number as well needs no such explanation.
    """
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
    return _with_notice(verdict, notice)


NODE_RUNTIME: Final = TargetId(namespace="runtime", name=CanonicalName("node"))


def _note_engines_node_mismatch(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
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
        and claim.declared_about == NODE_RUNTIME
        and versions.admits(claim.expression, claim.scheme, version) is False
    )
    if not outside:
        return verdict
    notice = Notice(code="engines_node_mismatch", evidence_ids=outside)
    return _with_notice(verdict, notice)


def _note_engines_node_undeclared(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
) -> Verdict:
    """Say what npm does when the release declares no ``engines.node`` at all.

    vue 3.5.13 has no ``engines`` field, so nothing relates it to any Node.js and the
    answer is ``evidence_not_found``. That alone reads as "nothing could be read", when
    the manifest was read and simply states no range: npm runs no Node.js version check
    for such a release (``engines.npm`` is checked on its own and is not this), and the
    publisher has said nothing about where it runs. The
    notice carries no evidence id, because the point is the absence of a declaration.
    """
    if (
        document is None
        or not isinstance(verdict, Unknown)
        or verdict.reason != "evidence_not_found"
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NodeRuntimeTarget)
        or any(
            isinstance(claim, CompatibilityStatement | InstallationGate)
            and claim.declared_about == NODE_RUNTIME
            for claim in document.claims
        )
    ):
        return verdict
    notice = Notice(code="engines_node_undeclared")
    return _with_notice(verdict, notice)


# Notices that already say which copy of the counterpart npm installs for the subject.
_COPY_NOTICES: Final = frozenset(
    {"counterpart_bundled", "counterpart_installed_under_alias"}
)


def _with_notice[V: Verdict](verdict: V, notice: Notice) -> V:
    """``verdict`` with ``notice`` added, keeping the notices in their canonical order."""
    return replace(verdict, notices=sorted_notices((*verdict.notices, notice)))


def _cited_gates(
    verdict: Unsupported, document: ReleaseDocument
) -> tuple[InstallationGate, ...]:
    """The installation gates an ``unsupported`` verdict rests on.

    Empty when the verdict cites anything that is not one of ``document``'s gates, so a
    note that describes how an installer treats those gates is never attached to an
    exclusion that came from somewhere else.
    """
    gates = {
        claim.evidence_id: claim
        for claim in document.claims
        if isinstance(claim, InstallationGate)
    }
    cited = tuple(gates.get(identifier) for identifier in verdict.verdict_evidence_ids)
    return tuple(gate for gate in cited if gate is not None) if all(cited) else ()


def _note_nested_copy(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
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
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NpmTarget)
        or any(notice.code in _COPY_NOTICES for notice in verdict.notices)
    ):
        return verdict
    cited = _cited_gates(verdict, document)
    if not cited or not all(not gate.peer and not gate.not_a_range for gate in cited):
        return verdict
    notice = Notice(
        code="counterpart_nested_copy", evidence_ids=verdict.verdict_evidence_ids
    )
    return _with_notice(verdict, notice)


def _note_peer_conflict(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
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
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, NpmTarget)
        or not isinstance(relation.declared_about, NpmTarget)
        or any(notice.code in _COPY_NOTICES for notice in verdict.notices)
    ):
        return verdict
    cited = _cited_gates(verdict, document)
    if not cited or not all(gate.peer and not gate.not_a_range for gate in cited):
        return verdict
    notice = Notice(
        code="counterpart_peer_conflict", evidence_ids=verdict.verdict_evidence_ids
    )
    return _with_notice(verdict, notice)


def _note_resolution_conflict(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
) -> Verdict:
    """Say so when a Requires-Dist exclusion means pip and uv cannot resolve the pair.

    tensorflow 2.18.0 requires ``numpy<2.1.0,>=1.26.0``, so numpy 2.1.0 is ``unsupported``.
    A Python environment holds one copy of each distribution, so unlike npm there is no
    nested copy to fall back on: pip's resolver (20.3 and later) stops with
    ResolutionImpossible and uv finds no solution when both are pinned. The note is the
    PyPI counterpart of ``counterpart_peer_conflict`` and is added only when every range
    the verdict cites is a Requires-Dist gate of the subject.
    """
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, PyPITarget)
        or not isinstance(relation.declared_about, PyPITarget)
    ):
        return verdict
    cited = _cited_gates(verdict, document)
    if not cited or any(gate.not_a_range for gate in cited):
        return verdict
    notice = Notice(
        code="counterpart_resolution_conflict",
        evidence_ids=verdict.verdict_evidence_ids,
    )
    return _with_notice(verdict, notice)


def _note_pip_skip(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
) -> Verdict:
    """Say what pip does with a release whose Requires-Python excludes the runtime.

    numpy 1.26.4 declares ``Requires-Python: >=3.9,<3.13``, so CPython 3.13.0 is
    ``unsupported``. pip enforces that field before it looks at any file: a pinned
    install finds no matching distribution, and an unpinned one picks the newest release
    whose Requires-Python admits the interpreter *and* that has a file pip can install
    there; a wheel-only release built for other CPythons is skipped as well. Both are
    what a caller asking "can I use this release" next needs to know. Added only when
    every range the verdict cites is the subject's own Requires-Python gate.
    """
    if (
        document is None
        or not isinstance(verdict, Unsupported)
        or not isinstance(relation.declaring, PyPITarget)
        or not isinstance(relation.declared_about, PythonRuntimeTarget)
    ):
        return verdict
    if not _cited_gates(verdict, document):
        return verdict
    notice = Notice(code="pip_skips_release", evidence_ids=verdict.verdict_evidence_ids)
    return _with_notice(verdict, notice)


def _note_unranged_optional_peer(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the subject names the counterpart only as a rangeless optional peer.

    typescript-eslint 8.15.0 against typescript stays ``no_declared_relationship``: the name sits
    in ``peerDependenciesMeta`` alone, which npm never turns into a version check. Only that
    answer gets the notice; any other verdict already rests on a real declaration.
    """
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
        _with_notice(verdict, notice),
        evidence,
    )


def _note_dev_dependency(
    verdict: Verdict,
    relation: ResolvedRelation,
    document: ReleaseDocument | None,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Say so when the subject names the counterpart in ``devDependencies``.

    A library that builds with typescript lists it there and nowhere else, so asking it
    about typescript stays ``no_declared_relationship``: npm installs development
    dependencies only for the package's own checkout, never for a project that depends on
    it. The notice carries the range as written, which tells the caller what the publisher
    developed against without passing it off as a requirement. Only that answer gets it;
    any other verdict already rests on a real declaration.
    """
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
        _with_notice(verdict, notice),
        (entry.evidence,),
    )


def _note_unselected_extra(
    verdict: Verdict, relation: ResolvedRelation, document: ReleaseDocument | None
) -> Verdict:
    """Say so when what the caller stated about the install removed the requirement.

    requests 2.32.3 requires ``PySocks!=1.5.7,>=1.5.6; extra == "socks"``. Asked with
    ``extras: []``, that requirement does not apply, so the answer is
    ``no_declared_relationship`` - true of that install, but it hides that the ``socks``
    extra brings PySocks in. The same holds for a stated ``python_version`` that a
    ``python_version < "3.11"`` marker excludes. The notice carries the marker as written
    and says which of the two removed it. Only a requirement whose marker was undecided
    before the statement qualifies; one that was always false says nothing about it.
    """
    declaring = relation.declaring
    if (
        document is None
        or not isinstance(verdict, Unknown)
        or verdict.reason != "no_declared_relationship"
        or not isinstance(declaring, PyPITarget)
        or (declaring.extras is None and declaring.environment is None)
    ):
        return verdict
    gate = next(
        (
            claim
            for claim in select_claims(document, TargetId.of(relation.declared_about))
            if isinstance(claim, InstallationGate)
            and claim.condition is not None
            and claim.condition.decidability == "always_false"
            and analyse_marker(claim.condition.expression).decidability
            in ("extra_guarded", "environment_dependent")
        ),
        None,
    )
    if gate is None or gate.condition is None:
        return verdict
    by_extras_alone = declaring.extras is not None and (
        settle_marker(
            analyse_marker(gate.condition.expression),
            extras=frozenset(str(extra) for extra in declaring.extras),
            environment={},
        ).decidability
        == "always_false"
    )
    return _with_notice(
        verdict,
        Notice(
            code=(
                "counterpart_extra_not_selected"
                if by_extras_alone
                else "counterpart_environment_excluded"
            ),
            evidence_ids=(gate.evidence_id,),
            detail=gate.condition.expression,
        ),
    )


def looks_for_reverse_declaration(verdict: Verdict) -> bool:
    return isinstance(verdict, Unknown) and verdict.reason in (
        "no_declared_relationship",
        "evidence_not_found",
    )


def _note_reverse_declaration(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring: ReleaseDocument | None,
    document: ReleaseDocument | None,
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
    if not looks_for_reverse_declaration(verdict):
        return verdict, ()
    if document is None:
        return verdict, ()
    claims = [
        claim
        for claim in select_claims(document, TargetId.of(relation.declaring))
        if isinstance(claim, InstallationGate)
        # A requirement the stated install already rules out declares nothing about it.
        and (claim.condition is None or claim.condition.decidability != "always_false")
    ]
    if not claims:
        return verdict, ()
    # setuptools 75.6.0 names pip only under `extra == "test"`: swapping the arguments
    # alone would still leave that unsettled, so the marker travels with the pointer.
    markers = tuple(
        dict.fromkeys(
            claim.condition.expression
            for claim in claims
            if claim.condition is not None
            and claim.condition.decidability != "always_true"
        )
    )
    conditional = len(markers) > 0 and all(
        claim.condition is not None and claim.condition.decidability != "always_true"
        for claim in claims
    )
    wanted = {claim.evidence_id for claim in claims}
    taken = {item.id for item in declaring.evidence} if declaring is not None else set()
    evidence = tuple(item for item in document.evidence if item.id in wanted)
    # An id the declaring document already uses would make two catalogue entries share
    # it; the notice is a pointer, so it is left out rather than allowed to blur them.
    if not evidence or any(item.id in taken for item in evidence):
        return verdict, ()
    notice = Notice(
        code="counterpart_declares_subject",
        evidence_ids=tuple(item.id for item in evidence),
        detail=" or ".join(markers) if conditional else None,
    )
    return (
        _with_notice(verdict, notice),
        evidence,
    )


def annotate(
    verdict: Verdict,
    relation: ResolvedRelation,
    declaring: ReleaseDocument | None,
    declared: ReleaseDocument | None,
    *,
    runtime_builds: NodeBuilds | None = None,
) -> tuple[Verdict, tuple[Evidence, ...]]:
    """Add every notice a decided verdict carries, with the evidence those notices cite.

    The notices never move the decision; each explains what an installer does with the
    declaration the verdict was computed from, or names a declaration next to it. They run
    in a fixed order because some read what an earlier one added: the nested-copy and
    peer-conflict notes stay silent once a bundled or aliased copy has been named.
    """
    verdict, reverse_evidence = _note_reverse_declaration(
        verdict, relation, declaring, declared
    )
    verdict = _note_runtime_lookalike(verdict, relation)
    verdict = _note_same_package(verdict, relation)
    verdict = _note_runtime_requirement_change(verdict, relation, declaring, declared)
    verdict = _note_dependency_change(verdict, relation, declaring, declared)
    verdict = _note_engines_node_mismatch(verdict, relation, declaring)
    verdict = _note_engines_node_undeclared(verdict, relation, declaring)
    verdict, wheel_evidence = _note_wheel_coverage(verdict, relation, declaring)
    verdict, alias_evidence = _note_aliased_copy(
        verdict,
        relation,
        declaring,
        taken={item.id for item in (*reverse_evidence, *wheel_evidence)},
    )
    verdict, peer_evidence = _note_unranged_optional_peer(verdict, relation, declaring)
    verdict, dev_evidence = _note_dev_dependency(verdict, relation, declaring)
    verdict = _note_unselected_extra(verdict, relation, declaring)
    verdict, extras_evidence = _note_unprovided_extras(verdict, relation, declaring)
    verdict, bundled_evidence = _note_bundled_copy(verdict, relation, declaring)
    verdict = _note_prerelease_exclusion(verdict, relation, declaring)
    verdict = _note_nested_copy(verdict, relation, declaring)
    verdict = _note_peer_conflict(verdict, relation, declaring)
    verdict = _note_resolution_conflict(verdict, relation, declaring)
    verdict = _note_pip_skip(verdict, relation, declaring)
    verdict, platform_evidence = _note_platform_restriction(verdict, declared)
    verdict, platform_environment_evidence = _note_platform_environment(
        verdict, relation, declaring, declared
    )
    verdict, python_evidence = _note_requires_python_environment(
        verdict, relation, declaring, declared
    )
    verdict, environment_wheel_evidence = _note_environment_wheels(
        verdict, relation, declaring, declared
    )
    verdict, build_evidence = _note_runtime_build(verdict, relation, runtime_builds)
    return verdict, (
        *reverse_evidence,
        *wheel_evidence,
        *alias_evidence,
        *peer_evidence,
        *dev_evidence,
        *extras_evidence,
        *bundled_evidence,
        *platform_evidence,
        *platform_environment_evidence,
        *python_evidence,
        *environment_wheel_evidence,
        *build_evidence,
    )
