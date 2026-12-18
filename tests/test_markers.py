"""PEP 508 marker analysis (03 [5] step 1, "marker 처리").

The server is never given the environment a marker would be evaluated in (02 refuses
codebase input), so ``analyse_marker`` may only report what holds across *every*
environment. The failure this guards against is assuming a marker true: a conditional
dependency silently promoted to an unconditional one would strengthen a verdict with no
trace left for the caller.
"""

import pytest

from dependency_compat_mcp.contracts.assembly import condition_out
from dependency_compat_mcp.domain.claims import (
    MarkerCondition,
    MarkerDecidability,
    analyse_marker,
    covers_every_python_version,
    settle_marker,
)
from dependency_compat_mcp.domain.diagnostics import guard_of


@pytest.mark.parametrize(
    "expression",
    [
        'extra == "dev"',
        'extra == "test" and python_version >= "3.10"',
        'python_version >= "3.10" and extra == "docs"',
    ],
)
def test_extra_guarded_markers_are_recognised_before_evaluation(
    expression: str,
) -> None:
    """An extra is not part of a default install, so it is never treated as satisfied.

    The check precedes evaluation because ``Marker.evaluate`` needs an ``extra`` value it
    would have to invent, and any invented value decides the claim.
    """
    assert analyse_marker(expression).decidability == "extra_guarded"


@pytest.mark.parametrize(
    "expression",
    [
        'python_version < "3.11"',
        'sys_platform == "win32"',
        'platform_machine == "arm64"',
        'implementation_name == "pypy"',
        'python_version >= "3.10" and sys_platform == "linux"',
    ],
)
def test_environment_dependent_markers_stay_undecided(expression: str) -> None:
    assert analyse_marker(expression).decidability == "environment_dependent"


@pytest.mark.parametrize(
    "expression",
    [
        # Sound-looking tautologies are still undecided: proving one needs reasoning over
        # the variable's whole domain, which `analyse_marker` deliberately does not attempt.
        'python_version >= "0"',
        'python_version > "1.0" or python_version <= "1.0"',
        'os_name != "definitely-not-an-os-name"',
        # These are the cases a sampled-environment implementation got WRONG, calling them
        # contradictions and dropping the claim. Each is satisfiable in a real environment
        # the sample simply did not contain, and dropping the claim would have made the
        # verdict stronger than its evidence.
        'python_version >= "3.15"',
        'sys_platform == "freebsd"',
        'platform_machine == "riscv64"',
        'implementation_name == "graalpy"',
        'python_version < "3.0" and python_version >= "4.0"',
        'sys_platform == "definitely-not-a-platform"',
    ],
)
def test_markers_naming_any_variable_stay_undecided(expression: str) -> None:
    """Naming a variable is enough to be undecidable, whatever the comparison says.

    The alternative - sampling representative environments and calling unanimity a proof -
    is unsound over open domains, and it decays: every new Python release moves past the
    sampled ceiling and turns another live marker into a false contradiction.
    """
    assert analyse_marker(expression).decidability == "environment_dependent"


def test_a_variable_named_only_inside_a_string_literal_is_not_a_variable() -> None:
    """`sys_platform == "extra"` compares against the word, it is not an extra guard."""
    assert (
        analyse_marker('sys_platform == "extra"').decidability
        == "environment_dependent"
    )


@pytest.mark.parametrize(
    "expression",
    [
        "python_version <",
        "not a marker at all",
        "",
        'python_version >= "3.10" and',
        '=== "3.10"',
        "python_version >= 3.10)",
        'undefined_variable == "x"',
    ],
)
def test_invalid_marker_syntax_degrades_instead_of_raising(expression: str) -> None:
    """Malformed metadata is a fact about the world, not a bug in the server.

    ``requires_dist`` comes from a third party; a raised exception here would fail a whole
    request over one unparseable line, when the honest answer is "this claim cannot be
    decided".
    """
    condition = analyse_marker(expression)

    assert condition.decidability == "environment_dependent"
    # The original text is preserved so it can be quoted back in evidence.
    assert condition.expression == expression


def test_decidability_is_always_one_of_the_four_declared_values() -> None:
    expressions = [
        'extra == "dev"',
        'python_version < "3.11"',
        'python_version >= "0"',
        'python_version < "3.0" and python_version >= "4.0"',
        "garbage",
        "",
        "\x00",
        'python_version == "3.13" or extra == "dev"',
        'python_full_version >= "3.13.0"',
    ]
    allowed: set[MarkerDecidability] = {
        "always_true",
        "always_false",
        "environment_dependent",
        "extra_guarded",
    }

    for expression in expressions:
        assert analyse_marker(expression).decidability in allowed


def test_no_real_marker_analyses_as_decided() -> None:
    """`always_true`/`always_false` are declared but unreachable from registry data.

    Every PEP 508 marker names at least one variable from the closed list, which routes it
    to `environment_dependent` before the constant-evaluation branch. An expression naming
    none - `"a" == "a"` - is not the tautology it looks like: `packaging` reads one side as
    an environment key, so evaluating it without an environment raises and the marker is
    again reported undecidable.

    This is pinned rather than left implicit because `condition_out` publishes a
    `decided_marker` shape for these two values. If a future change to `analyse_marker`
    makes them reachable, that shape starts appearing in responses, and this test is what
    forces that to be a reviewed decision instead of a surprise in the contract.
    """
    reachable = {
        analyse_marker(expression).decidability
        for expression in (
            'extra == "dev"',
            'python_version < "3.11"',
            'python_version >= "0"',
            'sys_platform == "win32"',
            "python_version == python_version",
            '"a" == "a"',
            '"3" < "4"',
            "garbage",
            "",
        )
    }
    assert reachable == {"environment_dependent", "extra_guarded"}


def test_a_decided_marker_projects_to_no_guard() -> None:
    """A guard is a condition the server *cannot* settle, so a settled one is not a guard.

    This is what keeps `ConditionalClaimOut.condition` honest: `conditional_claim` accepts
    only the two undecidable kinds, and the projection is where that narrowing happens.
    """
    for decidability in ("always_true", "always_false"):
        assert (
            guard_of(MarkerCondition(expression="x", decidability=decidability)) is None
        )
    assert (
        guard_of(MarkerCondition(expression="x", decidability="environment_dependent"))
        is not None
    )


def test_condition_out_is_total_over_every_declared_decidability() -> None:
    """The projection must answer for all four values, reachable or not."""
    shapes = {
        decidability: condition_out(
            MarkerCondition(expression="x", decidability=decidability)
        ).kind
        for decidability in (
            "always_true",
            "always_false",
            "environment_dependent",
            "extra_guarded",
        )
    }
    assert shapes == {
        "always_true": "decided_marker",
        "always_false": "decided_marker",
        "environment_dependent": "environment_marker",
        "extra_guarded": "extra_marker",
    }
    assert condition_out(None).kind == "unconditional"


# --------------------------------------------------------------------------------------
# Python-version partitions
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expressions",
    [
        (
            'python_version < "3.11"',
            'python_version == "3.11"',
            'python_version >= "3.12"',
        ),
        ('python_version <= "3.9"', 'python_version > "3.9"'),
        ("python_version < '3.10'", "'3.10' <= python_version"),
        ('python_version != "3.8"', 'python_version == "3.8"'),
        ('python_version < "3.0" or python_version >= "3.0"',),
        (
            '(python_version >= "3.9" and python_version < "3.12") or python_version < "3.9"',
            'python_version >= "3.12"',
        ),
        ('python_version < "4.0"', 'python_version >= "4.0"'),
        ('python_version >= "0.0"',),
    ],
)
def test_python_version_markers_covering_every_version_are_recognised(
    expressions: tuple[str, ...],
) -> None:
    assert covers_every_python_version([analyse_marker(e) for e in expressions])


@pytest.mark.parametrize(
    "expressions",
    [
        (),
        ('python_version >= "3.0"',),
        # The gap is 3.11 alone, or a version past every literal.
        ('python_version < "3.11"', 'python_version >= "3.12"'),
        ('python_version < "3.11"', 'python_version > "3.11"'),
        (
            'python_version >= "3.9" and python_version < "3.14"',
            'python_version < "3.9"',
        ),
        # 2.x minors above any real one still exist in the domain.
        ('python_version >= "3.0"', 'python_version < "2.7"'),
        # Shapes outside the argument: other variables, other operators, other literals.
        ('python_version < "3.11"', 'python_version >= "3.11" or os_name == "nt"'),
        ('python_full_version < "3.11.0"', 'python_full_version >= "3.11.0"'),
        (
            'python_version < "3.11"',
            'python_version ~= "3.11"',
            'python_version > "3.11"',
        ),
        ('python_version < "3.11"', 'python_version >= "3.11.0"'),
        ('python_version < "3.11"', 'python_version in "3.11 3.12"'),
        ('python_version < "3.11"', 'extra == "x" or python_version >= "3.11"'),
        # Made of the right tokens, but not a marker at all.
        ('python_version < "3.11"', '(python_version >= "3.11"'),
        # Made of the right tokens, but comparing two literals or two variables.
        ('python_version >= "0.0" or "1.0" < "2.0"',),
        ('python_version >= "0.0" or python_version < python_version',),
        ('python_version >= "0.0" or "1.0"',),
        ('< "3.0"', 'python_version >= "3.0"'),
    ],
)
def test_python_version_markers_with_a_gap_or_another_shape_are_not(
    expressions: tuple[str, ...],
) -> None:
    assert not covers_every_python_version([analyse_marker(e) for e in expressions])


@pytest.mark.parametrize(
    ("expression", "extras", "decidability", "variables"),
    [
        ('extra == "socks"', {"socks"}, "always_true", ()),
        ('extra == "socks"', set(), "always_false", ()),
        ('extra == "socks"', {"all"}, "always_false", ()),
        ('extra == "Socks"', {"socks"}, "always_true", ()),
        ('"socks" == extra', {"socks"}, "always_true", ()),
        ('extra != "dev"', set(), "always_true", ()),
        ('extra == "a" or extra == "b"', {"b"}, "always_true", ()),
        (
            'python_version < "3.10" and extra == "all"',
            {"all"},
            "environment_dependent",
            ("python_version",),
        ),
        ('python_version < "3.10" and extra == "all"', set(), "always_false", ()),
        (
            'extra == "a" or sys_platform == "win32"',
            set(),
            "environment_dependent",
            ("sys_platform",),
        ),
        ('extra == "a" or sys_platform == "win32"', {"a"}, "always_true", ()),
        (
            '(extra == "a" or extra == "b") and os_name == "nt"',
            {"b"},
            "environment_dependent",
            ("os_name",),
        ),
    ],
)
def test_stated_extras_settle_only_the_extra_part_of_a_marker(
    expression: str,
    extras: set[str],
    decidability: MarkerDecidability,
    variables: tuple[str, ...],
) -> None:
    """pip applies a requirement when its marker holds for the base install or for any
    selected extra; every other variable stays as open as it was."""
    settled = settle_marker(
        analyse_marker(expression), extras=frozenset(extras), environment={}
    )

    assert settled.decidability == decidability
    assert settled.variables == variables
    assert settled.expression == expression


def test_an_extra_compared_other_than_by_equality_stays_open() -> None:
    settled = settle_marker(
        analyse_marker('python_version > "3" and extra in "abc"'),
        extras=frozenset({"a"}),
        environment={},
    )

    assert settled.decidability == "environment_dependent"
    assert settled.variables == ("python_version",)


def test_extras_leave_a_marker_without_an_extra_untouched() -> None:
    condition = analyse_marker('python_version < "3.10"')

    assert (
        settle_marker(condition, extras=frozenset({"all"}), environment={}) is condition
    )


@pytest.mark.parametrize(
    "expression", ['extra == "a" and', '"x" == "x" and extra == "a"']
)
def test_a_marker_extras_cannot_read_is_left_guarded(expression: str) -> None:
    """Unsettled is weaker than the evidence, never stronger, so it is the fallback."""
    condition = analyse_marker(expression)

    assert (
        settle_marker(condition, extras=frozenset({"a"}), environment={}) is condition
    )


@pytest.mark.parametrize(
    ("expression", "extras", "environment", "decidability", "variables"),
    [
        (
            'python_version < "3.11"',
            None,
            {"python_version": "3.12"},
            "always_false",
            (),
        ),
        (
            'python_version < "3.11"',
            None,
            {"python_version": "3.10"},
            "always_true",
            (),
        ),
        (
            'python_version < "3.11" and sys_platform == "win32"',
            None,
            {"python_version": "3.10"},
            "environment_dependent",
            ("sys_platform",),
        ),
        (
            'sys_platform == "win32" and extra == "a"',
            frozenset({"a"}),
            {"sys_platform": "linux"},
            "always_false",
            (),
        ),
        (
            'sys_platform == "win32" and extra == "a"',
            None,
            {"sys_platform": "win32"},
            "extra_guarded",
            ("extra",),
        ),
        ('platform_machine == ""', None, {"platform_machine": ""}, "always_true", ()),
        (
            'python_full_version >= "3.14"',
            None,
            {"python_full_version": "3.14.0+"},
            "always_true",
            (),
        ),
        (
            'platform_release >= "5.10"',
            None,
            {"platform_release": "6.8.0"},
            "always_true",
            (),
        ),
        (
            'platform_release >= "5.10"',
            None,
            {"platform_release": "6.8.0-generic"},
            "always_false",
            (),
        ),
    ],
)
def test_a_stated_environment_settles_the_variables_it_names(
    expression: str,
    extras: frozenset[str] | None,
    environment: dict[str, str],
    decidability: MarkerDecidability,
    variables: tuple[str, ...],
) -> None:
    """Each stated comparison is evaluated by packaging, as pip evaluates it."""
    settled = settle_marker(
        analyse_marker(expression), extras=extras, environment=environment
    )

    assert settled.decidability == decidability
    assert settled.variables == variables
    assert settled.expression == expression
