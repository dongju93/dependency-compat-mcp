"""Parsed targets: the only way an identifier reaches the decision procedure.

02 requires that ``namespace + name + version`` be fully parsed before any evaluation
runs. This module owns that boundary. :class:`CanonicalName` and :class:`ExactVersion`
have no public constructor path other than the namespace parsers below, so "an
unvalidated string flowed into the verdict" has no representation.

Two rules drive every parser here:

* **No silent correction.** A parser that canonicalises must round-trip: serialising the
  parse result has to reproduce the caller's input byte for byte. ``v22.17.0`` is an
  input error, not a quiet rewrite to ``22.17.0``.
* **No cross-ecosystem version syntax.** PEP 440 is parsed by ``packaging``; npm SemVer by
  ``node-semver``. The :class:`VersionScheme` tag rides along on the value so a later
  comparison cannot mix them by accident.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import ClassVar, Final, Literal, Self, assert_never

import nodesemver
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from dependency_compat_mcp.domain.errors import InputError

__all__ = [
    "ENVIRONMENT_VARIABLES",
    "MAX_EXTRAS",
    "MAX_NAMESPACE_LENGTH",
    "MAX_NAME_LENGTH",
    "MAX_VERSION_LENGTH",
    "NAMESPACE_PATTERN",
    "NPM_ENVIRONMENT_VARIABLES",
    "REGISTERED_NAMESPACES",
    "REGISTERED_RUNTIME_NAMES",
    "CanonicalName",
    "ExactVersion",
    "Namespace",
    "NodeRuntimeTarget",
    "NpmTarget",
    "Pep440Version",
    "PyPITarget",
    "PythonRuntimeTarget",
    "RegistryClass",
    "RuntimeClass",
    "SemverVersion",
    "Target",
    "TargetClass",
    "TargetId",
    "VersionScheme",
    "check_pair",
    "classify",
    "name_of",
    "namespace_of",
    "parse_environment",
    "parse_extras",
    "parse_namespace",
    "parse_npm_environment",
    "parse_npm_name",
    "parse_pep440_version",
    "parse_pypi_name",
    "parse_semver_version",
    "parse_target",
    "scheme_of",
    "shares_runtime_name",
    "target_id",
    "version_of",
]

# --------------------------------------------------------------------------------------
# Scalar contract limits (02). Kept here so the JSON Schema and the parser cannot drift.
# --------------------------------------------------------------------------------------

MAX_NAMESPACE_LENGTH: Final = 32
MAX_NAME_LENGTH: Final = 200
MAX_VERSION_LENGTH: Final = 100
MAX_EXTRAS: Final = 16
# macOS reports platform_version as the whole kernel banner, past 100 characters.
MAX_ENVIRONMENT_VALUE_LENGTH: Final = 256
# Every PEP 508 environment variable except `extra`, which `extras` states instead.
ENVIRONMENT_VARIABLES: Final[tuple[str, ...]] = (
    "implementation_name",
    "implementation_version",
    "os_name",
    "platform_machine",
    "platform_python_implementation",
    "platform_release",
    "platform_system",
    "platform_version",
    "python_full_version",
    "python_version",
    "sys_platform",
)
_PYTHON_VERSION_RE: Final = re.compile(r"^[0-9]+\.[0-9]+$")
# The platform an npm install runs on, in the names npm's own --os, --cpu and --libc
# settings take and npm-install-checks compares against a manifest's fields.
NPM_ENVIRONMENT_VARIABLES: Final[tuple[str, ...]] = ("os", "cpu", "libc")
# The values Node reports as process.platform and process.arch, and the two libc families
# npm detects on Linux. A name outside these never matches a manifest written for Node,
# so it is refused, with Node's spelling where a common other spelling is recognised.
_NPM_ENVIRONMENT_VALUES: Final[dict[str, tuple[str, ...]]] = {
    "os": (
        "aix",
        "android",
        "cygwin",
        "darwin",
        "freebsd",
        "haiku",
        "linux",
        "netbsd",
        "openbsd",
        "sunos",
        "win32",
    ),
    "cpu": (
        "arm",
        "arm64",
        "ia32",
        "loong64",
        "mips",
        "mipsel",
        "ppc",
        "ppc64",
        "riscv64",
        "s390",
        "s390x",
        "x64",
    ),
    "libc": ("glibc", "musl"),
}
_NPM_ENVIRONMENT_SPELLINGS: Final[dict[str, str]] = {
    "windows": "win32",
    "win": "win32",
    "win64": "win32",
    "macos": "darwin",
    "mac": "darwin",
    "osx": "darwin",
    "x86_64": "x64",
    "amd64": "x64",
    "x86": "ia32",
    "i386": "ia32",
    "i686": "ia32",
    "aarch64": "arm64",
    "gnu": "glibc",
}

# Environment values one interpreter always reports together. Each row is one platform
# or one implementation; a key whose value picks out a single row fills the row's other
# keys, and a stated value that disagrees with that row is a contradiction. `os_name`
# picks out no row (`posix` is Linux and macOS alike) but is still checked. Only rows
# CPython's own `sys.platform`, `platform.system()` and `os.name` tie one-to-one are
# listed: Cygwin, MSYS2, FreeBSD, Android and iOS report other pairings, so those
# values fill nothing.
_LINKED_VALUES: Final[tuple[tuple[tuple[tuple[str, str], ...], ...], ...]] = (
    (
        (("sys_platform", "linux"), ("platform_system", "Linux"), ("os_name", "posix")),
        (
            ("sys_platform", "darwin"),
            ("platform_system", "Darwin"),
            ("os_name", "posix"),
        ),
        (
            ("sys_platform", "win32"),
            ("platform_system", "Windows"),
            ("os_name", "nt"),
        ),
    ),
    (
        (
            ("implementation_name", "cpython"),
            ("platform_python_implementation", "CPython"),
        ),
        (("implementation_name", "pypy"), ("platform_python_implementation", "PyPy")),
        (
            ("implementation_name", "graalpy"),
            ("platform_python_implementation", "GraalVM"),
        ),
    ),
)
_UNLINKING_KEYS: Final = frozenset({"os_name"})
NAMESPACE_PATTERN: Final = r"^[a-z][a-z0-9_-]{0,31}$"

type Namespace = Literal["pypi", "npm", "runtime"]
type RuntimeName = Literal["python", "node"]
type VersionScheme = Literal["pep440", "semver"]

REGISTERED_NAMESPACES: Final[frozenset[str]] = frozenset({"pypi", "npm", "runtime"})
REGISTERED_RUNTIME_NAMES: Final[frozenset[str]] = frozenset({"python", "node"})

_NAMESPACE_RE: Final = re.compile(NAMESPACE_PATTERN)
# PEP 508 name grammar, applied case-insensitively before canonicalisation.
_PYPI_NAME_RE: Final = re.compile(
    r"^([A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])$"
)
# npm package name grammar: optional @scope/ prefix, url-safe. The unscoped part may hold
# capitals: npm stopped accepting them for new packages, but packages published before
# that keep their names, and the registry still serves them under exactly those letters -
# `JSONStream` is one, a dependency of browserify among many others. Its lookups are
# case-sensitive (`jsonstream` is a 404), so a capital is kept, never folded, and a name
# that matches no package comes back `release_not_found` rather than as malformed input.
# The scope keeps the lowercase grammar: npm user and organisation names are lowercase.
_NPM_NAME_RE: Final = re.compile(
    r"^(?:@[a-z0-9\-~][a-z0-9\-._~]*/)?[A-Za-z0-9\-~][A-Za-z0-9\-._~]*$"
)
# npm's own limit is 214, but 02's shared 200-character cap is checked first and always
# binds, so it is not restated here: a second, unreachable bound would read like an
# enforced npm rule while never running.
_CONTROL_CHARS_RE: Final = re.compile(r"[\x00-\x1f\x7f]")


# --------------------------------------------------------------------------------------
# Validated scalars
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CanonicalName:
    """A name already interpreted by its namespace's grammar.

    Only :func:`parse_target` (and the pack loader, which reuses the same parsers) can
    produce one, so no function downstream needs to re-validate a name.
    """

    value: str

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class Pep440Version:
    """An exact PEP 440 release, with the original spelling preserved.

    ``raw`` is the identity. It is already canonical - the parser rejects any spelling that
    would round-trip differently - so two values are the same release exactly when their
    ``raw`` matches, and ``parsed`` is excluded from equality as a derived view.
    """

    raw: str
    parsed: Version = field(compare=False)

    scheme: ClassVar[VersionScheme] = "pep440"

    def __str__(self) -> str:
        return self.raw


@dataclass(frozen=True, slots=True)
class SemverVersion:
    """An exact npm SemVer release, with the original spelling preserved.

    ``parsed`` is excluded from equality and hashing, and here that is load-bearing rather
    than tidy: ``nodesemver.SemVer`` inherits ``object.__eq__``, so comparing it would make
    two independent parses of the same string unequal. Every derived comparison - cache
    keys, set membership, "is this the same release" - would then be silently wrong, and
    only on the npm side, because ``packaging.Version`` does implement value equality.
    ``raw`` is canonical and therefore a sound identity on its own.
    """

    raw: str
    parsed: nodesemver.SemVer = field(compare=False)

    scheme: ClassVar[VersionScheme] = "semver"

    def __str__(self) -> str:
        return self.raw


type ExactVersion = Pep440Version | SemverVersion


def scheme_of(version: ExactVersion) -> VersionScheme:
    """Return the syntax a comparison must use for ``version``."""
    match version:
        case Pep440Version():
            return "pep440"
        case SemverVersion():
            return "semver"
        case _:
            assert_never(version)


# --------------------------------------------------------------------------------------
# Target sum type
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PyPITarget:
    name: CanonicalName
    version: Pep440Version
    # The extras the install selects, as in `pip install fastapi[all]==0.115.6`, each
    # normalised per PEP 685. `None` means the caller did not say, which leaves every
    # extra-guarded requirement open; an empty set means a plain install, which settles
    # them all as not applying. Only the declaring side's selection is ever read.
    extras: frozenset[CanonicalName] | None = None
    # The PEP 508 environment values the caller stated (`python_version`, `sys_platform`
    # ...), sorted by name. Markers on these are settled; any other marker stays open.
    environment: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True, slots=True)
class NpmTarget:
    name: CanonicalName
    version: SemverVersion
    # The platform the install runs on (`os`, `cpu`, `libc`), sorted by name, as npm's
    # --os, --cpu and --libc settings state it. A manifest's own platform fields are
    # checked against these; a field left out stays open.
    environment: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True, slots=True)
class PythonRuntimeTarget:
    version: Pep440Version

    @property
    def name(self) -> CanonicalName:
        return CanonicalName("python")


@dataclass(frozen=True, slots=True)
class NodeRuntimeTarget:
    version: SemverVersion

    @property
    def name(self) -> CanonicalName:
        return CanonicalName("node")


type Target = PyPITarget | NpmTarget | PythonRuntimeTarget | NodeRuntimeTarget


def namespace_of(target: Target) -> Namespace:
    match target:
        case PyPITarget():
            return "pypi"
        case NpmTarget():
            return "npm"
        case PythonRuntimeTarget() | NodeRuntimeTarget():
            return "runtime"
        case _:
            assert_never(target)


def version_of(target: Target) -> ExactVersion:
    match target:
        case PyPITarget(version=version) | PythonRuntimeTarget(version=version):
            return version
        case NpmTarget(version=version) | NodeRuntimeTarget(version=version):
            return version
        case _:
            assert_never(target)


def name_of(target: Target) -> CanonicalName:
    match target:
        case PyPITarget(name=name) | NpmTarget(name=name):
            return name
        case PythonRuntimeTarget() | NodeRuntimeTarget():
            return target.name
        case _:
            assert_never(target)


def shares_runtime_name(target: Target) -> bool:
    """Whether a package argument carries a registered runtime's name.

    ``npm:node`` is a real package (a Node.js binary distribution) and ``pypi:python`` is
    no project at all, but both are what a caller writes when it means the runtime.
    """
    return (
        isinstance(target, PyPITarget | NpmTarget)
        and str(target.name) in REGISTERED_RUNTIME_NAMES
    )


@dataclass(frozen=True, slots=True)
class TargetId:
    """A versionless identity: what a claim is *about*.

    ``requires_dist`` names a package, not a release, so a claim's subject cannot carry a
    version without inventing one.
    """

    namespace: Namespace
    name: CanonicalName

    @classmethod
    def of(cls, target: Target) -> Self:
        return cls(namespace=namespace_of(target), name=name_of(target))


def target_id(target: Target) -> TargetId:
    return TargetId.of(target)


# --------------------------------------------------------------------------------------
# Rule keys (03 [2]): runtimes are keyed by name, registries are not
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RegistryClass:
    """A registry namespace. Package names are unbounded, so the name is not part of the key."""

    namespace: Literal["pypi", "npm"]


@dataclass(frozen=True, slots=True)
class RuntimeClass:
    """A runtime. The server knows a finite set, so the name *is* part of the key."""

    name: RuntimeName


type TargetClass = RegistryClass | RuntimeClass


def classify(target: Target) -> TargetClass:
    match target:
        case PyPITarget():
            return RegistryClass("pypi")
        case NpmTarget():
            return RegistryClass("npm")
        case PythonRuntimeTarget():
            return RuntimeClass("python")
        case NodeRuntimeTarget():
            return RuntimeClass("node")
        case _:
            assert_never(target)


# --------------------------------------------------------------------------------------
# Boundary parsers
# --------------------------------------------------------------------------------------


def _reject_untrimmed(field: str, raw: str, *, maximum: int) -> None:
    if not raw:
        raise InputError("empty_value", f"{field} must not be empty.", field=field)
    if len(raw) > maximum:
        raise InputError(
            "value_too_long",
            f"{field} must be at most {maximum} characters.",
            field=field,
        )
    if raw != raw.strip():
        raise InputError(
            "surrounding_whitespace",
            f"{field} must not have leading or trailing whitespace; "
            "the server does not trim input.",
            field=field,
        )
    if _CONTROL_CHARS_RE.search(raw):
        raise InputError(
            "control_character",
            f"{field} must not contain control characters.",
            field=field,
        )


def parse_namespace(raw: str) -> Namespace:
    _reject_untrimmed("namespace", raw, maximum=MAX_NAMESPACE_LENGTH)
    if not _NAMESPACE_RE.match(raw):
        raise InputError(
            "namespace_syntax",
            f"namespace {raw!r} does not match {NAMESPACE_PATTERN}.",
            field="namespace",
        )
    if raw not in REGISTERED_NAMESPACES:
        registered = ", ".join(sorted(REGISTERED_NAMESPACES))
        raise InputError(
            "namespace_not_registered",
            f"namespace {raw!r} is not registered. Registered namespaces: {registered}.",
            field="namespace",
        )
    # Narrowed by the membership test above.
    return raw  # pyrefly: ignore[bad-return]


def parse_pypi_name(raw: str) -> CanonicalName:
    _reject_untrimmed("name", raw, maximum=MAX_NAME_LENGTH)
    if not _PYPI_NAME_RE.match(raw):
        raise InputError(
            "name_syntax",
            f"{raw!r} is not a valid PyPI project name.{_requirement_hint(raw)}",
            field="name",
        )
    return CanonicalName(str(canonicalize_name(raw)))


def _requirement_hint(raw: str) -> str:
    """Name the fix when the name field holds a whole requirement, as copied from a lock
    or requirements file: ``Django==5.1.4``, ``Django[argon2]``, ``numpy; python_version
    < "3.12"``. The project name inside it is valid; the extras, specifier and marker are
    what the field cannot take, and the generic syntax error does not say so.
    """
    try:
        requirement = Requirement(raw)
    except InvalidRequirement:
        return ""
    if (
        requirement.name == raw
    ):  # pragma: no cover - the name grammar already accepted it
        return ""
    extras = (
        f" Pass its extras as extras: {sorted(requirement.extras)!r}."
        if requirement.extras
        else ""
    )
    return (
        f" It reads as a requirement for {requirement.name!r}; pass the project name "
        "alone in name and its exact release in version. Version specifiers and "
        f"environment markers are not accepted.{extras}"
    )


def parse_npm_name(raw: str) -> CanonicalName:
    _reject_untrimmed("name", raw, maximum=MAX_NAME_LENGTH)
    if not _NPM_NAME_RE.match(raw):
        raise InputError(
            "name_syntax",
            f"{raw!r} is not a valid npm package name.{_npm_spec_hint(raw)}",
            field="name",
        )
    # npm names are already their own canonical form; nothing to fold.
    return CanonicalName(raw)


def _npm_spec_hint(raw: str) -> str:
    """Name the fix when the name field holds an install spec: ``react@19.0.0`` or
    ``@types/react@^19``. A scoped name's own leading ``@`` is not a separator, so only
    a later ``@`` with a valid package name in front of it counts.
    """
    package, separator, spec = raw.rpartition("@")
    if not (separator and package and spec and _NPM_NAME_RE.match(package)):
        return ""
    return (
        f" It reads as {package!r} followed by '@{spec}'; pass the package name alone "
        "in name and its exact release in version."
    )


# Spellings of a registered runtime that a caller plausibly reaches for. Only a hint in
# the refusal: the name is still refused, because a silently accepted alias would be the
# correction the module rules out.
_RUNTIME_SPELLINGS: Final[dict[str, RuntimeName]] = {
    "python": "python",
    "python3": "python",
    "cpython": "python",
    "py": "python",
    "node": "node",
    "nodejs": "node",
    "node.js": "node",
}


def parse_runtime_name(raw: str) -> RuntimeName:
    _reject_untrimmed("name", raw, maximum=MAX_NAME_LENGTH)
    if raw not in REGISTERED_RUNTIME_NAMES:
        registered = ", ".join(sorted(REGISTERED_RUNTIME_NAMES))
        meant = _RUNTIME_SPELLINGS.get(raw.casefold())
        hint = f" Pass {meant!r} for this runtime." if meant is not None else ""
        raise InputError(
            "runtime_not_registered",
            f"runtime {raw!r} is not registered. Registered runtimes: {registered}."
            f"{hint}",
            field="name",
        )
    return raw  # pyrefly: ignore[bad-return]


# A word where a version belongs: `latest`, `next`, `lts/iron`, `stable`. Neither grammar
# accepts one, but the generic syntax error reads as a typo, while the caller usually holds
# an npm dist-tag or a release channel and needs to be told that nothing resolves it here.
# `v22` and the like are left to the canonical-form errors, which already name the fix,
# and a bare `x` is npm's wildcard, which the range error describes.
_TAG_LIKE_RE: Final = re.compile(r"(?![vV]\d)(?![xX]$)[A-Za-z][A-Za-z0-9._/-]*")


def _reject_tag(raw: str) -> None:
    if _TAG_LIKE_RE.fullmatch(raw):
        raise InputError(
            "version_syntax",
            f"{raw!r} names a tag or release channel, not a version. The server "
            "resolves no tags, so pass the exact release it points to (for example, "
            "'1.2.3').",
            field="version",
        )


def parse_pep440_version(raw: str) -> Pep440Version:
    """Parse an exact PEP 440 release, rejecting anything the parser would rewrite."""
    _reject_untrimmed("version", raw, maximum=MAX_VERSION_LENGTH)
    _reject_tag(raw)
    try:
        parsed = Version(raw)
    except InvalidVersion as exc:
        raise InputError(
            "version_syntax",
            _pep440_range_message(raw)
            or f"{raw!r} is not an exact PEP 440 version: {exc}",
            field="version",
        ) from exc
    if str(parsed) != raw:
        raise InputError(
            "version_not_canonical",
            f"{raw!r} is not written in canonical PEP 440 form ({str(parsed)!r}); "
            "the server does not normalise versions on the caller's behalf.",
            field="version",
        )
    return Pep440Version(raw=raw, parsed=parsed)


def _reject_local(version: Pep440Version) -> Pep440Version:
    """Refuse a local version label, which no PyPI release can carry.

    ``pip freeze`` prints torch as ``2.5.1+cu121`` when the wheel came from PyTorch's own
    index. PyPI rejects uploads with a local label (PEP 440), so looking it up could only
    answer ``release_not_found`` and name PyPI's latest torch, which reads as if 2.5.1 did
    not exist. The message names the public version PyPI does publish instead.
    """
    local = version.parsed.local
    if local is None:
        return version
    public = version.parsed.public
    raise InputError(
        "version_local",
        f"{version.raw!r} carries the local version label '+{local}', which PyPI never "
        "publishes (PEP 440): such builds come from another package index. Pass the "
        f"public version {public!r} to check the release PyPI publishes.",
        field="version",
    )


def _pep440_range_message(raw: str) -> str | None:
    """Say a range is a range, as the npm parser does, instead of quoting the version
    grammar at it. ``==5.1.4`` pins one release, so the message names the bare form that
    the field does take; ``5.*`` is a wildcard that no specifier set accepts on its own.
    """
    message = (
        f"{raw!r} is not an exact PEP 440 version. Ranges, wildcards and unions are "
        "not accepted."
    )
    if "*" in raw and "," not in raw and not raw.startswith(("=", "<", ">", "!", "~")):
        return message
    try:
        specifiers = list(SpecifierSet(raw))
    except InvalidSpecifier:
        return None
    if len(specifiers) == 1 and specifiers[0].operator in {"==", "==="}:
        pinned = specifiers[0].version
        try:
            exact = str(Version(pinned)) == pinned
        except InvalidVersion:
            exact = False
        if exact:
            message += f" A pin names one release; pass {pinned!r} itself."
    return message


# The sentence both runtime parsers append to `runtime_patch_required`. A release line is
# the shape the question usually arrives in - `requires_python` and `engines.node` are
# written per line, and `.python-version` and `.nvmrc` hold one - so the refusal has to
# name the tool that does take it. Shared, so the two runtimes cannot drift into giving
# different advice for the same mistake.
_LINE_GRANULARITY_HINT: Final = (
    "A bare release line is not a release this server can compare; to ask about the line "
    "itself, call get_compatibility_context on the package and compare the constraint it "
    "declares."
)

# One or two numeric components and nothing else: `22`, `22.11`. Exactly the shape of a
# Node release line, and never the shape of an exact SemVer release, so recognising it
# here takes nothing away from `parse_semver_version`.
_NODE_RELEASE_LINE_RE: Final = re.compile(r"\d+(?:\.\d+)?")


def _parse_python_runtime_version(raw: str) -> Pep440Version:
    """Parse a concrete CPython release, including its patch component.

    ``3.13`` is well-formed PEP 440, so without this it would parse, miss the release
    index and come back as ``release_not_found`` - a factual claim that CPython 3.13 does
    not exist. Refusing here keeps the two apart: a line is a contract violation the
    caller can fix, not a fact about the runtime.

    The message names the tool that *does* answer a line-shaped question, because the
    caller is a language model and this string is the only place it learns that asking
    about ``requires_python`` at line granularity is in scope at all - just not here.
    """
    version = parse_pep440_version(raw)
    if len(version.parsed.release) < 3:
        raise InputError(
            "runtime_patch_required",
            "Python runtime version must include major, minor, and patch components "
            f"(for example, '3.13.7'). {_LINE_GRANULARITY_HINT}",
            field="version",
        )
    return version


def parse_semver_version(raw: str) -> SemverVersion:
    """Parse an exact npm SemVer release, rejecting ranges and non-canonical spellings."""
    _reject_untrimmed("version", raw, maximum=MAX_VERSION_LENGTH)
    _reject_tag(raw)
    try:
        canonical = nodesemver.valid(raw, loose=False)
    except (ValueError, TypeError) as exc:  # pragma: no cover - defensive
        raise InputError(
            "version_syntax",
            f"{raw!r} is not an exact npm SemVer version.",
            field="version",
        ) from exc
    if canonical is None:
        # `=19.0.0` is npm's exact-match range, which strict node-semver refuses as a
        # version. Route it to the canonical-form error, which already names the prefix.
        stripped = (
            nodesemver.valid(raw[1:], loose=False) if raw.startswith("=") else None
        )
        if stripped is not None and str(stripped) == raw[1:]:
            raise InputError(
                "version_not_canonical",
                f"{raw!r} is not written in canonical SemVer form ({raw[1:]!r}); the "
                "server does not "
                "normalise versions on the caller's behalf, so a 'v' or '=' prefix or "
                "'+' build metadata is refused rather than dropped.",
                field="version",
            )
        raise InputError(
            "version_syntax",
            f"{raw!r} is not an exact npm SemVer version. Ranges, wildcards and unions "
            "are not accepted.",
            field="version",
        )
    # `nodesemver.valid` returns a SemVer object, not a string; comparing it to `raw`
    # directly would reject every well-formed version. Serialise it first - which is also
    # exactly the round-trip the no-silent-correction rule asks for.
    canonical_text = str(canonical)
    if canonical_text != raw:
        raise InputError(
            "version_not_canonical",
            f"{raw!r} is not written in canonical SemVer form ({canonical_text!r}); "
            "the server does not normalise versions on the caller's behalf, so a 'v' "
            "or '=' prefix or '+' build metadata is refused rather than dropped.",
            field="version",
        )
    return SemverVersion(raw=raw, parsed=nodesemver.make_semver(raw, loose=False))


def _parse_node_runtime_version(raw: str) -> SemverVersion:
    """Parse a concrete Node release, telling a release line from a malformed version.

    The line check runs *before* the shared SemVer parser rather than after it, which is
    the mirror image of the Python side and forced by the two grammars: ``3.13`` is valid
    PEP 440 and can only be caught once parsed, while ``22`` never reaches a parsed form
    at all - node-semver simply refuses it.

    Without this a caller holding an ``.nvmrc`` is told its contents are a range, wildcard
    or union. That is both wrong - ``22`` is none of those - and unactionable, and it would
    make the same mistake answer differently on the two runtimes.
    """
    _reject_untrimmed("version", raw, maximum=MAX_VERSION_LENGTH)
    if _NODE_RELEASE_LINE_RE.fullmatch(raw):
        raise InputError(
            "runtime_patch_required",
            "Node runtime version must include major, minor, and patch components "
            f"(for example, '22.11.0'). {_LINE_GRANULARITY_HINT}",
            field="version",
        )
    return parse_semver_version(raw)


def parse_extras(raw: Sequence[str]) -> frozenset[CanonicalName]:
    """Normalise the extras an install selects, as pip does (PEP 685).

    An extra name follows the project-name grammar, so the same pattern and the same
    normalisation apply: ``Standard`` and ``standard`` select one extra.
    """
    if len(raw) > MAX_EXTRAS:
        raise InputError(
            "value_too_long",
            f"extras lists {len(raw)} names; at most {MAX_EXTRAS} are accepted.",
            field="extras",
        )
    extras: set[CanonicalName] = set()
    for item in raw:
        _reject_untrimmed("extras", item, maximum=MAX_NAME_LENGTH)
        if not _PYPI_NAME_RE.match(item):
            raise InputError(
                "name_syntax",
                f"{item!r} is not a valid extra name. Pass each extra alone, as in "
                "'standard' for fastapi[standard].",
                field="extras",
            )
        extras.add(CanonicalName(str(canonicalize_name(item))))
    return frozenset(extras)


def parse_environment(raw: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """Check the PEP 508 values an install states, and fill the values the interpreter
    reports with them: ``python_version`` from ``python_full_version``, ``platform_system``
    and ``os_name`` from ``sys_platform`` (or the reverse), and one implementation name
    from the other. torch 2.5.1 requires triton only where ``platform_system == "Linux"``;
    ``{"sys_platform": "linux"}`` settles that marker as pip on Linux would.
    """
    values: dict[str, str] = {}
    for key, value in raw.items():
        if key not in ENVIRONMENT_VARIABLES:
            hint = " State extras in extras instead." if key == "extra" else ""
            raise InputError(
                "environment_variable_not_registered",
                f"{key!r} is not a PEP 508 environment variable.{hint} Accepted: "
                f"{', '.join(ENVIRONMENT_VARIABLES)}.",
                field="environment",
            )
        # platform.machine() and friends return "" when the interpreter cannot tell, and
        # packaging compares that like any other string, so empty is a real value here.
        if value:
            _reject_untrimmed(
                "environment", value, maximum=MAX_ENVIRONMENT_VALUE_LENGTH
            )
        values[key] = value
    python_version = values.get("python_version")
    if python_version is not None and not _PYTHON_VERSION_RE.match(python_version):
        raise InputError(
            "version_syntax",
            f"python_version is {python_version!r}; PEP 508 spells it as major.minor, "
            "for example '3.12'. Put a full release in python_full_version.",
            field="environment",
        )
    full = values.get("python_full_version")
    if full is not None:
        # A non-tagged CPython build reports "3.14.0+"; packaging repairs that suffix to
        # "+local" before it compares, so read the release the same way.
        repaired = f"{full}local" if full.endswith("+") else full
        try:
            release = Version(repaired).release
        except InvalidVersion:
            raise InputError(
                "version_syntax",
                f"python_full_version is {full!r}, which is not a Python release.",
                field="environment",
            ) from None
        line = ".".join(str(part) for part in (*release, 0)[:2])
        if python_version is None:
            values["python_version"] = line
        elif python_version != line:
            raise InputError(
                "environment_inconsistent",
                f"python_version {python_version!r} and python_full_version {full!r} "
                "name different Python lines.",
                field="environment",
            )
    _fill_linked(values)
    return tuple(sorted(values.items()))


def parse_npm_environment(raw: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """Check the platform an npm install states, in npm's own names.

    ``{"os": "linux", "cpu": "x64"}`` is what ``npm install --os=linux --cpu=x64`` checks
    a manifest's ``os`` and ``cpu`` fields against. ``x86_64`` or ``windows`` never match
    a field written for Node, so they are refused with the name Node uses.
    """
    values: dict[str, str] = {}
    for key, value in raw.items():
        allowed = _NPM_ENVIRONMENT_VALUES.get(key)
        if allowed is None:
            raise InputError(
                "environment_variable_not_registered",
                f"{key!r} is not an npm platform setting. Accepted for an npm target: "
                f"{', '.join(NPM_ENVIRONMENT_VARIABLES)}.",
                field="environment",
            )
        _reject_untrimmed("environment", value, maximum=MAX_ENVIRONMENT_VALUE_LENGTH)
        if value not in allowed:
            spelling = _NPM_ENVIRONMENT_SPELLINGS.get(value.lower())
            hint = (
                f" Node calls it {spelling!r}."
                if spelling is not None and spelling in allowed
                else ""
            )
            raise InputError(
                "environment_value_not_registered",
                f"{key} {value!r} is not a value Node reports.{hint} Accepted: "
                f"{', '.join(allowed)}.",
                field="environment",
            )
        values[key] = value
    return tuple(sorted(values.items()))


def _fill_linked(values: dict[str, str]) -> None:
    for rows in _LINKED_VALUES:
        matches = [
            row
            for row in rows
            if any(
                values.get(key) == value
                for key, value in row
                if key not in _UNLINKING_KEYS
            )
        ]
        if not matches:
            continue
        (row, *others) = matches
        conflicts = [
            f"{key} {values[key]!r}"
            for key, value in row
            if key in values and values[key] != value
        ]
        if others or conflicts:
            stated = ", ".join(
                f"{key} {values[key]!r}" for key, _ in rows[0] if key in values
            )
            raise InputError(
                "environment_inconsistent",
                f"{stated} cannot all be reported by one interpreter.",
                field="environment",
            )
        for key, value in row:
            values.setdefault(key, value)


def _three_part(release: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in (*release, 0, 0)[:3])


def check_pair(subject: Target, counterpart: Target) -> None:
    """Refuse a PyPI install environment that contradicts the Python runtime beside it.

    In ``pypi`` x ``runtime:python`` the runtime *is* the interpreter. An environment that
    names another Python line or release, or another implementation (``runtime:python``
    releases are CPython's), describes a different install, and answering one of the two
    would quietly drop the other. Agreeing or unstated values pass. The full version is
    compared as pip compares it, by its three-part release.
    """
    for package, other in ((subject, counterpart), (counterpart, subject)):
        if not (
            isinstance(package, PyPITarget)
            and package.environment
            and isinstance(other, PythonRuntimeTarget)
        ):
            continue
        values = dict(package.environment)
        runtime = other.version.parsed.release
        conflicts: list[str] = []
        line = values.get("python_version")
        if line is not None and line != ".".join(str(p) for p in (*runtime, 0)[:2]):
            conflicts.append(f"python_version {line!r}")
        full = values.get("python_full_version")
        if full is not None:
            # parse_environment has already checked that it parses.
            stated = Version(f"{full}local" if full.endswith("+") else full).release
            if _three_part(stated) != _three_part(runtime):
                conflicts.append(f"python_full_version {full!r}")
        for key, cpython in (
            ("implementation_name", "cpython"),
            ("platform_python_implementation", "CPython"),
        ):
            if values.get(key, cpython) != cpython:
                conflicts.append(f"{key} {values[key]!r}")
        if conflicts:
            raise InputError(
                "environment_inconsistent",
                f"environment states {', '.join(conflicts)}, but the other argument is "
                f"runtime:python {other.version.raw}, which is the interpreter here "
                "(CPython). Drop those keys or make them match the runtime.",
                field="environment",
            )


def parse_target(
    namespace: str,
    name: str,
    version: str,
    extras: Sequence[str] | None = None,
    environment: Mapping[str, str] | None = None,
) -> Target:
    """Parse one ``TargetInput`` into the domain sum type.

    The fields are checked in the 02 order (namespace grammar and registration, then the
    namespace's name parser, then its exact-version parser) so the reported error names
    the first field that actually failed. ``extras`` describe a PyPI install and
    ``environment`` a PyPI or npm one, so elsewhere they are refused as soon as the
    namespace is known; where they apply they are checked last.
    """
    parsed_namespace = parse_namespace(namespace)
    if environment is not None and parsed_namespace == "runtime":
        raise InputError(
            "environment_not_applicable",
            "environment describes the install of a PyPI or npm release; a runtime "
            "target is the interpreter itself. Leave environment out.",
            field="environment",
        )
    if extras is not None and parsed_namespace != "pypi":
        raise InputError(
            "extras_not_applicable",
            "extras select optional dependency groups of a PyPI release; "
            f"a {parsed_namespace} target has none. Leave extras out.",
            field="extras",
        )
    match parsed_namespace:
        case "pypi":
            return PyPITarget(
                name=parse_pypi_name(name),
                version=_reject_local(parse_pep440_version(version)),
                extras=None if extras is None else parse_extras(extras),
                environment=(
                    None if environment is None else parse_environment(environment)
                ),
            )
        case "npm":
            return NpmTarget(
                name=parse_npm_name(name),
                version=parse_semver_version(version),
                environment=(
                    None if environment is None else parse_npm_environment(environment)
                ),
            )
        case "runtime":
            match parse_runtime_name(name):
                case "python":
                    return PythonRuntimeTarget(
                        version=_parse_python_runtime_version(version)
                    )
                case "node":
                    return NodeRuntimeTarget(
                        version=_parse_node_runtime_version(version)
                    )
                case never:
                    assert_never(never)
        case _:
            assert_never(parsed_namespace)
