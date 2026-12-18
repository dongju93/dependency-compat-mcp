"""The 02 input contract, exercised through :func:`parse_target`.

Two properties matter more than any single case here:

* the parser never *silently corrects* anything, so a spelling that ``packaging`` or
  ``node-semver`` would rewrite is an input error rather than a quiet rewrite, and
* the parser is total on strings: every string either yields a ``Target`` or an
  :class:`InputError`. Any other exception type would escape the MCP boundary as an
  unclassified crash instead of a contract violation the caller can act on.
"""

import random
from typing import Final

import nodesemver
import pytest
from packaging.version import Version

from dependency_compat_mcp.domain.errors import InputError
from dependency_compat_mcp.domain.targets import (
    MAX_NAME_LENGTH,
    NodeRuntimeTarget,
    NpmTarget,
    Pep440Version,
    PyPITarget,
    PythonRuntimeTarget,
    RegistryClass,
    RuntimeClass,
    SemverVersion,
    Target,
    check_pair,
    classify,
    name_of,
    namespace_of,
    parse_target,
    version_of,
)


def _semver(raw: str) -> SemverVersion:
    """Build a SemVer value directly, for tests whose subject is not SemVer parsing."""
    return SemverVersion(raw=raw, parsed=nodesemver.make_semver(raw, loose=False))


# --------------------------------------------------------------------------------------
# Accepted input
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("namespace", "name", "version", "expected_name"),
    [
        # The *name* is canonicalised (PyPI folds case and separators); the version is not.
        ("pypi", "Django", "5.2", "django"),
        ("pypi", "zope.interface", "5.0", "zope-interface"),
        ("pypi", "Flask_SQLAlchemy", "3.1.1", "flask-sqlalchemy"),
        ("pypi", "a", "1.0", "a"),
        # Trailing zeros are canonical PEP 440; `packaging` does not strip them.
        ("pypi", "django", "5.2.0.0", "django"),
        ("pypi", "django", "1.0.0a0", "django"),
        pytest.param("npm", "react", "19.1.1", "react"),
        pytest.param("npm", "@scope/pkg~ish", "1.0.0", "@scope/pkg~ish"),
        pytest.param("npm", "~tilde-start", "0.0.1", "~tilde-start"),
        pytest.param("npm", "node-fetch", "3.3.2-beta.1", "node-fetch"),
        # A name published before npm required lowercase keeps its capitals.
        pytest.param("npm", "JSONStream", "1.3.5", "JSONStream"),
        ("runtime", "python", "3.13.0", "python"),
        pytest.param("runtime", "node", "22.17.0", "node"),
    ],
)
def test_valid_input_parses_and_preserves_the_version_spelling(
    namespace: str, name: str, version: str, expected_name: str
) -> None:
    target = parse_target(namespace, name, version)

    assert namespace_of(target) == namespace
    assert str(name_of(target)) == expected_name
    # Round-trip: the caller's version string survives byte for byte.
    assert str(version_of(target)) == version


def test_registry_and_runtime_targets_get_the_expected_variant() -> None:
    assert isinstance(parse_target("pypi", "django", "5.2"), PyPITarget)
    assert isinstance(parse_target("runtime", "python", "3.13.0"), PythonRuntimeTarget)


# --------------------------------------------------------------------------------------
# Rejected input: one table, because every row is the same contract
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("namespace", "name", "version", "code", "field"),
    [
        # Missing / empty strings.
        ("", "django", "5.2", "empty_value", "namespace"),
        ("pypi", "", "5.2", "empty_value", "name"),
        ("pypi", "django", "", "empty_value", "version"),
        # Surrounding whitespace is never trimmed for the caller.
        (" pypi", "django", "5.2", "surrounding_whitespace", "namespace"),
        ("pypi", " django", "5.2", "surrounding_whitespace", "name"),
        ("pypi", "django ", "5.2", "surrounding_whitespace", "name"),
        ("pypi", "django", " 5.2", "surrounding_whitespace", "version"),
        ("pypi", "django", "5.2\n", "surrounding_whitespace", "version"),
        # Control characters.
        ("pypi", "dj\x00ango", "5.2", "control_character", "name"),
        ("pypi", "django", "5.\x1f2", "control_character", "version"),
        ("pypi", "django", "5.2\x7f", "control_character", "version"),
        # Over-length.
        ("p" * 33, "django", "5.2", "value_too_long", "namespace"),
        ("pypi", "d" * (MAX_NAME_LENGTH + 1), "5.2", "value_too_long", "name"),
        ("pypi", "django", "1." + "0" * 100, "value_too_long", "version"),
        # An npm name beyond npm's own 214-character ceiling. The shared 200-character
        # limit of 02 fires first, which is why `_NPM_MAX_NAME_LENGTH` is unreachable.
        ("npm", "n" * 215, "1.0.0", "value_too_long", "name"),
        # Namespace pattern violations (uppercase, leading digit, illegal character).
        ("Pypi", "django", "5.2", "namespace_syntax", "namespace"),
        ("1pypi", "django", "5.2", "namespace_syntax", "namespace"),
        ("py.pi", "django", "5.2", "namespace_syntax", "namespace"),
        # Syntactically fine but not registered.
        ("maven", "org.example:lib", "1.0", "namespace_not_registered", "namespace"),
        ("product", "postgres", "17", "namespace_not_registered", "namespace"),
        ("cargo", "serde", "1.0.0", "namespace_not_registered", "namespace"),
        # Registered namespace, unregistered runtime.
        ("runtime", "ruby", "3.3.0", "runtime_not_registered", "name"),
        ("runtime", "deno", "2.0.0", "runtime_not_registered", "name"),
        ("runtime", "Python", "3.13", "runtime_not_registered", "name"),
        # Name grammar.
        ("pypi", "_leading-underscore", "1.0", "name_syntax", "name"),
        ("pypi", "trailing-", "1.0", "name_syntax", "name"),
        ("pypi", "has space", "1.0", "name_syntax", "name"),
        ("npm", ".hidden", "1.0.0", "name_syntax", "name"),
        ("npm", "@scope/", "1.0.0", "name_syntax", "name"),
        ("npm", "@Scope/pkg", "1.0.0", "name_syntax", "name"),
        # A URL is not a name, in either registry.
        ("pypi", "https://example.invalid/pkg", "1.0", "name_syntax", "name"),
        ("npm", "https://example.invalid/pkg", "1.0.0", "name_syntax", "name"),
        # Ranges, wildcards and unions are not exact versions.
        ("pypi", "django", ">=3.10,<3.14", "version_syntax", "version"),
        ("pypi", "django", "^19", "version_syntax", "version"),
        ("pypi", "django", "1.x", "version_syntax", "version"),
        ("pypi", "django", "1.2 || 2.0", "version_syntax", "version"),
        ("pypi", "django", "*", "version_syntax", "version"),
        ("runtime", "python", ">=3.10,<3.14", "version_syntax", "version"),
        ("runtime", "python", "3.13", "runtime_patch_required", "version"),
        ("runtime", "python", "3", "runtime_patch_required", "version"),
        # The same mistake on the other runtime, and it must not answer differently.
        ("runtime", "node", "22", "runtime_patch_required", "version"),
        ("runtime", "node", "22.11", "runtime_patch_required", "version"),
        ("npm", "react", ">=18", "version_syntax", "version"),
        ("npm", "react", "^19", "version_syntax", "version"),
        ("npm", "react", "1.x", "version_syntax", "version"),
        ("npm", "react", "1.2 || 2.0", "version_syntax", "version"),
        ("npm", "react", "~19.1", "version_syntax", "version"),
        ("runtime", "node", "*", "version_syntax", "version"),
        # Exact but non-canonical: the parser would rewrite these, so it refuses instead.
        ("runtime", "node", "v22.17.0", "version_not_canonical", "version"),
        ("npm", "react", "v19.1.1", "version_not_canonical", "version"),
        ("npm", "react", "19.1.1+build.5", "version_not_canonical", "version"),
        ("pypi", "django", "1.0.0-alpha", "version_not_canonical", "version"),
        ("pypi", "django", "1.0.0-RC1", "version_not_canonical", "version"),
        ("pypi", "django", "1.0.0.RC1", "version_not_canonical", "version"),
        ("pypi", "django", "01.2", "version_not_canonical", "version"),
        ("pypi", "django", "5.2.dev01", "version_not_canonical", "version"),
        ("runtime", "python", "v3.13", "version_not_canonical", "version"),
        # PyPI never publishes a local version, so the lookup could only miss.
        ("pypi", "torch", "2.5.1+cu121", "version_local", "version"),
    ],
)
def test_invalid_input_is_an_input_error_with_a_stable_code(
    namespace: str, name: str, version: str, code: str, field: str
) -> None:
    with pytest.raises(InputError) as caught:
        parse_target(namespace, name, version)

    assert caught.value.code == code
    assert caught.value.field == field


@pytest.mark.parametrize(
    ("namespace", "name", "version"),
    [
        ("npm", "react", "latest"),
        ("npm", "react", "next"),
        ("pypi", "django", "latest"),
        ("runtime", "node", "lts/iron"),
        ("runtime", "python", "stable"),
    ],
)
def test_a_tag_in_place_of_a_version_is_named_as_one(
    namespace: str, name: str, version: str
) -> None:
    """A dist-tag or channel is not a typo; the caller needs to hear nothing resolves it."""
    with pytest.raises(InputError) as caught:
        parse_target(namespace, name, version)

    assert caught.value.code == "version_syntax"
    assert str(caught.value).startswith(f"{version!r} names a tag or release channel")


@pytest.mark.parametrize("version", ["x", "v22", "1.x"])
def test_wildcards_and_prefixes_keep_their_own_errors(version: str) -> None:
    with pytest.raises(InputError) as caught:
        parse_target("npm", "react", version)

    assert "names a tag" not in str(caught.value)


@pytest.mark.parametrize(
    ("namespace", "name", "named"),
    [
        ("pypi", "Django==5.1.4", "'Django'"),
        ("pypi", "Django[argon2]", "'Django'"),
        ("pypi", "numpy; python_version < '3.12'", "'numpy'"),
        ("npm", "react@19.0.0", "'react' followed by '@19.0.0'"),
        ("npm", "@types/react@^19", "'@types/react' followed by '@^19'"),
    ],
)
def test_a_requirement_or_install_spec_in_the_name_field_is_named_as_one(
    namespace: str, name: str, named: str
) -> None:
    """Copied from a lock file or an install command, the name carries its version along.

    The project name inside is valid, so the refusal says which part to keep.
    """
    version = "5.1.4" if namespace == "pypi" else "19.0.0"
    with pytest.raises(InputError) as caught:
        parse_target(namespace, name, version)

    assert caught.value.code == "name_syntax"
    assert named in str(caught.value)
    assert "pass the" in str(caught.value)


@pytest.mark.parametrize(
    ("namespace", "name"),
    [
        ("pypi", "has space"),
        ("pypi", "https://example.invalid/pkg"),
        ("npm", "@types/react@"),
        ("npm", "@scope/"),
        ("npm", "https://example.invalid/pkg"),
    ],
)
def test_other_bad_names_get_no_requirement_hint(namespace: str, name: str) -> None:
    with pytest.raises(InputError) as caught:
        parse_target(namespace, name, "1.0.0")

    assert caught.value.code == "name_syntax"
    assert "reads as" not in str(caught.value)


@pytest.mark.parametrize(
    ("name", "meant"),
    [
        ("Python", "python"),
        ("python3", "python"),
        ("cpython", "python"),
        ("nodejs", "node"),
        ("Node.js", "node"),
    ],
)
def test_another_spelling_of_a_runtime_is_refused_with_the_registered_one(
    name: str, meant: str
) -> None:
    """Refused, not aliased: accepting it would be the silent correction the parsers avoid."""
    with pytest.raises(InputError) as caught:
        parse_target("runtime", name, "22.0.0" if meant == "node" else "3.12.0")

    assert caught.value.code == "runtime_not_registered"
    assert str(caught.value).endswith(f"Pass {meant!r} for this runtime.")


def test_an_unknown_runtime_gets_no_spelling_hint() -> None:
    with pytest.raises(InputError) as caught:
        parse_target("runtime", "ruby", "3.3.0")

    assert "Pass " not in str(caught.value)


@pytest.mark.parametrize(
    ("version", "pinned"),
    [
        (">=5", None),
        (">=3.10,<3.14", None),
        ("~=5.1", None),
        ("5.*", None),
        ("==5.1.*", None),
        ("*", None),
        ("==5.1.4", "5.1.4"),
        ("===5.1.4", "5.1.4"),
    ],
)
def test_a_pep440_range_is_called_a_range(version: str, pinned: str | None) -> None:
    """The npm parser already says so; PyPI used to quote the version grammar instead."""
    with pytest.raises(InputError) as caught:
        parse_target("pypi", "django", version)

    message = str(caught.value)
    assert caught.value.code == "version_syntax"
    assert "Ranges, wildcards and unions are not accepted." in message
    if pinned is None:
        assert "A pin names one release" not in message
    else:
        assert message.endswith(f"pass {pinned!r} itself.")


def test_npm_exact_match_operator_is_a_canonical_form_error() -> None:
    """`=19.0.0` is npm's exact-match range; the fix is to drop the prefix, not a range."""
    with pytest.raises(InputError) as caught:
        parse_target("npm", "react", "=19.0.0")

    assert caught.value.code == "version_not_canonical"
    assert "('19.0.0')" in str(caught.value)


@pytest.mark.parametrize(("name", "version"), [("python", "3.13"), ("node", "22")])
def test_the_patch_requirement_names_the_tool_that_answers_a_line_question(
    name: str, version: str
) -> None:
    """The refusal has to be actionable, or the caller only learns it asked wrongly.

    A release line is the shape the question naturally arrives in - `requires_python` and
    `engines.node` are written per line, `.python-version` and `.nvmrc` hold one - so the
    error is where a caller finds out that `get_compatibility_context` takes it.

    Both runtimes are asserted because the two versions reach the refusal by different
    routes: `3.13` parses as PEP 440 and is rejected after, `22` is rejected before the
    SemVer parser would call it a range.
    """
    with pytest.raises(InputError) as caught:
        parse_target("runtime", name, version)

    assert "get_compatibility_context" in str(caught.value)


def test_a_node_release_line_is_not_reported_as_a_range() -> None:
    """The old message was wrong on its face: `22` is not a range, wildcard or union.

    Pinned separately from the code because a caller that reads only the prose would be
    sent looking for a range it never wrote.
    """
    with pytest.raises(InputError) as caught:
        parse_target("runtime", "node", "22")

    assert "range" not in str(caught.value).lower()


@pytest.mark.parametrize("version", ["*", ">=18", "1.x", "^19", "v22.17.0"])
def test_node_line_detection_does_not_swallow_a_genuinely_malformed_version(
    version: str,
) -> None:
    """Only the line shape is intercepted; everything else still reaches the SemVer rules."""
    with pytest.raises(InputError) as caught:
        parse_target("runtime", "node", version)

    assert caught.value.code != "runtime_patch_required"


@pytest.mark.parametrize(
    ("namespace", "name", "version"),
    [
        ("pypi", "django", "1.0.0-alpha"),
        ("runtime", "python", "v3.13"),
        ("npm", "react", "v19.1.1"),
        ("npm", "react", "19.1.1+build.5"),
    ],
)
def test_non_canonical_version_error_says_the_server_does_not_normalise(
    namespace: str, name: str, version: str
) -> None:
    """The message has to explain *why* a parseable version was refused.

    Without it the caller reads "invalid version" for a string its own tooling accepts and
    has no way to learn that the fix is to send the canonical spelling.
    """
    with pytest.raises(InputError) as caught:
        parse_target(namespace, name, version)

    message = str(caught.value).lower()
    assert "canonical" in message
    assert "does not normalise" in message or "does not strip" in message


def test_semver_canonicality_compares_serialised_forms() -> None:
    """Regression: `nodesemver.valid` returns a ``SemVer``, not a ``str``.

    Comparing that object with the raw string is always unequal, which once made the
    parser reject every well-formed npm and node version as "non-canonical". The check has
    to serialise first - which is also exactly the round-trip the rule asks for.
    """
    assert nodesemver.valid("19.1.1", loose=False) != "19.1.1"
    assert str(nodesemver.valid("19.1.1", loose=False)) == "19.1.1"

    assert str(version_of(parse_target("npm", "react", "19.1.1"))) == "19.1.1"
    with pytest.raises(InputError) as caught:
        parse_target("npm", "react", "v19.1.1")
    assert caught.value.code == "version_not_canonical"


# --------------------------------------------------------------------------------------
# Properties. Hand-rolled deterministic generation: hypothesis is not a dependency, and a
# fixed seed keeps a failure reproducible from the test name alone.
# --------------------------------------------------------------------------------------

_SEED: Final = 20260812
_JUNK_ALPHABET: Final = (
    "abcXYZ019._-~@/:\\ \t\n\x00\x1f>=<^*|,+!?'\"()[]{}%$#ü中\U0001f600"
)
_NAMESPACE_POOL: Final = (
    "pypi",
    "npm",
    "runtime",
    "maven",
    "product",
    "PYPI",
    "runtime ",
    "",
)
_NAME_POOL: Final = (
    "django",
    "Django",
    "react",
    "@scope/pkg",
    "python",
    "node",
    "ruby",
    "",
    "x" * 300,
    "https://example.invalid/p",
    "ünicode",
)
_VERSION_POOL: Final = (
    "5.2",
    "3.13",
    "1.0.0",
    "22.17.0",
    "19.1.1",
    "v22.17.0",
    "1.0.0-alpha",
    ">=3.10,<3.14",
    "^19",
    "1.x",
    "1.2 || 2.0",
    "*",
    "",
    "0" * 300,
    "ü1.0",
)


def _junk(rng: random.Random) -> str:
    return "".join(rng.choice(_JUNK_ALPHABET) for _ in range(rng.randrange(0, 24)))


def _generated_inputs(count: int) -> list[tuple[str, str, str]]:
    rng = random.Random(_SEED)
    return [
        (
            rng.choice((*_NAMESPACE_POOL, _junk(rng))),
            rng.choice((*_NAME_POOL, _junk(rng))),
            rng.choice((*_VERSION_POOL, _junk(rng))),
        )
        for _ in range(count)
    ]


def test_property_parse_target_is_total_over_arbitrary_strings() -> None:
    """Every string is either a ``Target`` or an ``InputError`` - never a stray exception.

    A ``TypeError`` or ``re`` error escaping here would surface to the caller as an
    unclassified tool crash, losing the ``code``/``field`` the MCP layer reports.
    """
    accepted = 0
    for namespace, name, version in _generated_inputs(4000):
        try:
            target = parse_target(namespace, name, version)
        except InputError:
            continue
        except Exception as exc:
            pytest.fail(
                f"parse_target({namespace!r}, {name!r}, {version!r}) raised "
                f"{type(exc).__name__}: {exc}"
            )
        accepted += 1
        assert isinstance(
            target, PyPITarget | NpmTarget | PythonRuntimeTarget | NodeRuntimeTarget
        )

    # A generator that accepts nothing would make the property vacuous.
    assert accepted > 0


def test_property_accepted_targets_round_trip_their_version_string() -> None:
    checked = 0
    for namespace, name, version in _generated_inputs(4000):
        try:
            target = parse_target(namespace, name, version)
        except InputError:
            continue
        assert str(version_of(target)) == version
        checked += 1

    assert checked > 0


def test_property_classify_returns_runtime_class_exactly_for_runtime_targets() -> None:
    """Runtimes are keyed by name, registries by namespace (03 [2]).

    The rule table is keyed on this classification, so a registry target that classified as
    a runtime - or the reverse - would select a rule for the wrong pair of things.
    """
    targets: tuple[Target, ...] = (
        parse_target("pypi", "django", "5.2"),
        parse_target("npm", "react", "19.1.1"),
        parse_target("runtime", "python", "3.13.0"),
        parse_target("runtime", "node", "22.17.0"),
        # A directly constructed value must classify identically: `classify` reads the
        # variant, never the construction path.
        NodeRuntimeTarget(version=_semver("20.0.0")),
        PyPITarget(
            name=parse_target("pypi", "a", "1.0").name,
            version=Pep440Version(raw="1.0", parsed=Version("1.0")),
        ),
    )

    for target in targets:
        is_runtime = isinstance(target, PythonRuntimeTarget | NodeRuntimeTarget)
        target_class = classify(target)
        assert isinstance(target_class, RuntimeClass) is is_runtime
        assert isinstance(target_class, RegistryClass) is not is_runtime
        if isinstance(target_class, RuntimeClass):
            assert target_class.name == str(name_of(target))
            assert namespace_of(target) == "runtime"


def test_extras_are_normalised_like_pip_reads_them() -> None:
    target = parse_target("pypi", "fastapi", "0.115.6", ["Standard", "all", "ALL"])

    assert isinstance(target, PyPITarget)
    assert {str(extra) for extra in target.extras or ()} == {"standard", "all"}


def test_unstated_and_empty_extras_stay_distinct() -> None:
    """``None`` leaves extra-guarded requirements open; ``[]`` is a plain install."""
    unstated = parse_target("pypi", "requests", "2.32.3")
    plain = parse_target("pypi", "requests", "2.32.3", [])

    assert isinstance(unstated, PyPITarget)
    assert isinstance(plain, PyPITarget)
    assert unstated.extras is None
    assert plain.extras == frozenset()


@pytest.mark.parametrize(
    ("namespace", "name", "version"),
    [("npm", "react", "19.0.0"), ("runtime", "python", "3.13.0")],
)
def test_extras_outside_pypi_are_refused(
    namespace: str, name: str, version: str
) -> None:
    with pytest.raises(InputError) as caught:
        parse_target(namespace, name, version, [])

    assert caught.value.code == "extras_not_applicable"
    assert caught.value.field == "extras"


@pytest.mark.parametrize(
    ("extras", "code"),
    [
        (["fastapi[standard]"], "name_syntax"),
        (["-dev"], "name_syntax"),
        ([" dev"], "surrounding_whitespace"),
        ([""], "empty_value"),
        ([f"e{index}" for index in range(17)], "value_too_long"),
    ],
)
def test_malformed_extras_are_input_errors(extras: list[str], code: str) -> None:
    with pytest.raises(InputError) as caught:
        parse_target("pypi", "fastapi", "0.115.6", extras)

    assert caught.value.code == code
    assert caught.value.field == "extras"


def test_an_environment_is_kept_sorted_and_fills_python_version() -> None:
    target = parse_target(
        "pypi",
        "pandas",
        "2.2.3",
        environment={"sys_platform": "linux", "python_full_version": "3.12.4"},
    )

    assert isinstance(target, PyPITarget)
    assert target.environment == (
        ("os_name", "posix"),
        ("platform_system", "Linux"),
        ("python_full_version", "3.12.4"),
        ("python_version", "3.12"),
        ("sys_platform", "linux"),
    )


@pytest.mark.parametrize(
    ("stated", "filled"),
    [
        (
            {"platform_system": "Windows"},
            {"sys_platform": "win32", "platform_system": "Windows", "os_name": "nt"},
        ),
        (
            {"sys_platform": "darwin", "os_name": "posix"},
            {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix"},
        ),
        (
            {"implementation_name": "pypy"},
            {"implementation_name": "pypy", "platform_python_implementation": "PyPy"},
        ),
        # Values that pair with more than one platform fill nothing.
        ({"os_name": "posix"}, {"os_name": "posix"}),
        ({"sys_platform": "cygwin"}, {"sys_platform": "cygwin"}),
        ({"sys_platform": "freebsd14"}, {"sys_platform": "freebsd14"}),
        (
            {"sys_platform": "android", "platform_system": "Android"},
            {"sys_platform": "android", "platform_system": "Android"},
        ),
    ],
)
def test_an_environment_fills_the_values_its_interpreter_reports_with_them(
    stated: dict[str, str], filled: dict[str, str]
) -> None:
    target = parse_target("pypi", "pandas", "2.2.3", environment=stated)

    assert isinstance(target, PyPITarget)
    assert dict(target.environment or ()) == filled


def test_unstated_and_empty_environments_stay_distinct() -> None:
    unstated = parse_target("pypi", "pandas", "2.2.3")
    empty = parse_target("pypi", "pandas", "2.2.3", environment={})

    assert isinstance(unstated, PyPITarget)
    assert isinstance(empty, PyPITarget)
    assert unstated.environment is None
    assert empty.environment == ()


@pytest.mark.parametrize(
    ("environment", "code", "fragment"),
    [
        ({"platform": "linux"}, "environment_variable_not_registered", "Accepted:"),
        ({"extra": "socks"}, "environment_variable_not_registered", "extras instead"),
        ({"python_version": "3.12.4"}, "version_syntax", "major.minor"),
        ({"python_full_version": "three"}, "version_syntax", "not a Python release"),
        (
            {"python_version": "3.11", "python_full_version": "3.12.4"},
            "environment_inconsistent",
            "different Python lines",
        ),
        ({"sys_platform": " linux"}, "surrounding_whitespace", ""),
        (
            {"sys_platform": "linux", "platform_system": "Darwin"},
            "environment_inconsistent",
            "one interpreter",
        ),
        (
            {"sys_platform": "win32", "os_name": "posix"},
            "environment_inconsistent",
            "os_name 'posix'",
        ),
        (
            {
                "implementation_name": "cpython",
                "platform_python_implementation": "PyPy",
            },
            "environment_inconsistent",
            "one interpreter",
        ),
    ],
)
def test_malformed_environments_are_input_errors(
    environment: dict[str, str], code: str, fragment: str
) -> None:
    with pytest.raises(InputError) as caught:
        parse_target("pypi", "pandas", "2.2.3", environment=environment)

    assert caught.value.code == code
    assert caught.value.field == "environment"
    assert fragment in str(caught.value)


@pytest.mark.parametrize(
    ("name", "version"), [("python", "3.13.0"), ("node", "22.11.0")]
)
def test_an_environment_on_a_runtime_is_refused(name: str, version: str) -> None:
    with pytest.raises(InputError) as caught:
        parse_target("runtime", name, version, environment={})

    assert caught.value.code == "environment_not_applicable"
    assert caught.value.field == "environment"


def test_an_npm_environment_states_the_platform_in_npms_names() -> None:
    target = parse_target(
        "npm", "fsevents", "2.3.3", environment={"os": "linux", "cpu": "x64"}
    )

    assert isinstance(target, NpmTarget)
    assert target.environment == (("cpu", "x64"), ("os", "linux"))
    plain = parse_target("npm", "fsevents", "2.3.3")
    assert isinstance(plain, NpmTarget)
    assert plain.environment is None


@pytest.mark.parametrize(
    ("environment", "code", "fragment"),
    [
        (
            {"sys_platform": "linux"},
            "environment_variable_not_registered",
            "Accepted for an npm target: os, cpu, libc.",
        ),
        (
            {"cpu": "x86_64"},
            "environment_value_not_registered",
            "Node calls it 'x64'.",
        ),
        (
            {"os": "Windows"},
            "environment_value_not_registered",
            "Node calls it 'win32'.",
        ),
        ({"libc": "uclibc"}, "environment_value_not_registered", "glibc, musl."),
        ({"os": " linux"}, "surrounding_whitespace", "environment"),
        ({"os": ""}, "empty_value", "environment"),
    ],
)
def test_an_npm_environment_refuses_what_node_never_reports(
    environment: dict[str, str], code: str, fragment: str
) -> None:
    with pytest.raises(InputError) as caught:
        parse_target("npm", "fsevents", "2.3.3", environment=environment)

    assert caught.value.code == code
    assert caught.value.field == "environment"
    assert fragment in str(caught.value)


def test_an_environment_takes_the_values_an_interpreter_really_reports() -> None:
    """``platform.machine()`` can be empty, a non-tagged build reports ``3.14.0+`` and
    macOS reports the whole kernel banner as ``platform_version``."""
    banner = (
        "Darwin Kernel Version 23.4.0: Fri Mar 15 00:10:42 PDT 2024; "
        "root:xnu-10063.101.17~1/RELEASE_ARM64_T6000"
    )
    target = parse_target(
        "pypi",
        "pandas",
        "2.2.3",
        environment={
            "platform_machine": "",
            "python_full_version": "3.14.0+",
            "platform_version": banner,
        },
    )

    assert isinstance(target, PyPITarget)
    assert dict(target.environment or ()) == {
        "platform_machine": "",
        "platform_version": banner,
        "python_full_version": "3.14.0+",
        "python_version": "3.14",
    }


@pytest.mark.parametrize(
    ("environment", "fragment"),
    [
        ({"python_version": "3.12"}, "python_version '3.12'"),
        ({"python_full_version": "3.13.1"}, "python_full_version '3.13.1'"),
        ({"implementation_name": "pypy"}, "implementation_name 'pypy'"),
        (
            {"platform_python_implementation": "PyPy"},
            "platform_python_implementation 'PyPy'",
        ),
    ],
)
def test_an_environment_that_contradicts_the_python_runtime_is_refused(
    environment: dict[str, str], fragment: str
) -> None:
    package = parse_target("pypi", "django", "5.2", environment=environment)
    runtime = parse_target("runtime", "python", "3.13.0")

    for pair in ((package, runtime), (runtime, package)):
        with pytest.raises(InputError) as caught:
            check_pair(*pair)
        assert caught.value.code == "environment_inconsistent"
        assert caught.value.field == "environment"
        assert fragment in str(caught.value)


@pytest.mark.parametrize(
    "environment",
    [
        None,
        {},
        {"python_full_version": "3.13.0", "sys_platform": "linux"},
        {"python_full_version": "3.13.0+", "implementation_name": "cpython"},
        {"python_version": "3.13", "platform_python_implementation": "CPython"},
    ],
)
def test_an_environment_that_agrees_with_the_python_runtime_passes(
    environment: dict[str, str] | None,
) -> None:
    check_pair(
        parse_target("pypi", "django", "5.2", environment=environment),
        parse_target("runtime", "python", "3.13.0"),
    )
    # Two packages share one environment; nothing to compare it with there.
    check_pair(
        parse_target("pypi", "django", "5.2", environment={"python_version": "3.8"}),
        parse_target("pypi", "asgiref", "3.8.1"),
    )


def test_a_local_pypi_version_names_the_public_one() -> None:
    with pytest.raises(InputError) as caught:
        parse_target("pypi", "torch", "2.5.1+cu121")

    message = str(caught.value)
    assert "'+cu121'" in message
    assert "Pass the public version '2.5.1'" in message
