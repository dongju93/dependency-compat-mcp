"""Tool description text, treated as part of the interface (02 "도구 설명 텍스트 계약").

The input schema decides whether a call is *valid*; the description decides whether the
caller makes it at all. Because the primary caller here is a language model, these strings
are not decoration - they are the only place the following four things are stated:

1. the single question the tool answers,
2. when to call it and when not to,
3. what argument order means, and where reverse reading is allowed,
4. that ``unknown`` is a normal result rather than a failure.

They live as module-level constants for one reason: a contract test has to compare them
against what ``tools/list`` actually publishes, and text duplicated at the registration
site would drift from the text reviewed here.

02 also fixes what must stay *out*: a supported-package list or coverage number (it goes
stale the moment a registry changes; ``limitations`` and ``sources_checked`` report
coverage per response), example JSON (the schema already carries it, and length buries
the part used to decide whether to call), and performance claims (they do not inform that
decision).

:data:`REQUIRED_ELEMENTS` exists so that "all four elements are present, in order" is a
machine-checked property instead of a review convention.

:data:`ARGUMENT_DESCRIPTIONS` carries the same idea one level down. Both tools take the
same argument type, so the type's own docstring cannot say which side of the question an
argument occupies; only per-argument text can, and it is published on the argument's
schema node rather than left to a caller who may never read the tool description in full.
"""

from dataclasses import dataclass
from typing import Final, Literal

__all__ = [
    "ARGUMENT_DESCRIPTIONS",
    "CHECK_COMPATIBILITY_DESCRIPTION",
    "GET_COMPATIBILITY_CONTEXT_DESCRIPTION",
    "REQUIRED_ELEMENTS",
    "SERVER_INSTRUCTIONS",
    "DescriptionElement",
]


SERVER_INSTRUCTIONS: Final[str] = (
    "Answers compatibility questions about exact, already-pinned releases of PyPI "
    "packages, npm packages, and the Python and Node runtimes. Every answer is derived "
    "from official sources read for that request - the package registries and the "
    "publishers' own runtime release and support schedules - so each one carries the "
    "sources it rests on. Use check_compatibility for a two-sided question about a "
    "named pair, and get_compatibility_context to pull one release's declared "
    "constraints so you can compare them with code you already "
    "hold - or, for a runtime release, the date it was published and the end of life "
    "its publisher states for that line. Both take exact releases only, down to the "
    "patch component for a runtime; a runtime held only as a release line such as 3.13 "
    "or 22 is not a release either tool can take, so call get_compatibility_context on "
    "the package instead and compare the line against the constraint it declares. The "
    "server never receives a repository, a file, or a search term, and it "
    "resolves neither ranges nor dependency graphs; a resolver is the right tool for "
    "those. An unknown result states that current evidence does not settle the "
    "question; decision_causes names what left it open, and sources_checked lists every "
    "lookup with the exact release it was made for."
)


CHECK_COMPATIBILITY_DESCRIPTION: Final[str] = (
    "Does one exact release work with another exact release, and on what evidence? "
    "Call this once both sides are pinned: a PyPI or npm release, or a Python or Node "
    "runtime. Do not call it with a version range or codebase contents. Argument "
    "order is meaning: for pypi -> pypi and npm -> npm, order fixes the declaring "
    "side, so swapping arguments asks another question. For pypi with runtime:python "
    "and npm with runtime:node the kind of target fixes the declaring side; "
    "relation.direction reports the reading. Pass the install's extras and environment "
    "when known (npm: os, cpu, libc), so markers and platform fields settle as "
    "installers settle them. A verdict of unknown is a normal result: the claim is not provable "
    "from current evidence. It is not an error and not a reason to retry: "
    "decision_causes names why it stayed open, and limitations and sources_checked "
    "carry the next thing to check."
)


GET_COMPATIBILITY_CONTEXT_DESCRIPTION: Final[str] = (
    "What does one exact release declare about compatibility? Call this when one "
    "target is pinned and you want what it declares. Do not call it with a version "
    "range, a repository path, or source text; the server never sees a codebase and "
    "compares nothing. This tool takes one target, so there is no argument order; order "
    "matters only in check_compatibility, where it fixes the declaring side for the "
    "pypi -> pypi and npm -> npm rules, the kind of target fixes it for runtimes, and "
    "relation.direction reports the reading. Each constraint carries a condition field: "
    "unconditional, an environment marker, or a selected extra. A runtime declares "
    "none, so it returns its release date and its line's end of life. An availability "
    "of unknown is a normal result: current evidence proves nothing. Not an error and "
    "not a reason to retry: limitations and sources_checked carry the next thing to "
    "check."
)


# Per-argument text, published on the argument's own schema node by
# `server._inline_argument_refs`.
#
# Every argument of both tools has the same type, so the model's own docstring says the
# same thing in every position and cannot distinguish them. Element 3 of the tool
# description states that argument order is meaning; these strings are where that meaning
# is attached to the individual argument a caller is filling in. They repeat the rule
# rather than referring to it, because a client that renders a parameter list may show
# only this line.
ARGUMENT_DESCRIPTIONS: Final[dict[str, dict[str, str]]] = {
    "check_compatibility": {
        "subject": (
            "First side of the pair: one exact release, given as namespace, name and "
            "version. Under the pypi -> pypi and npm -> npm rules this is the declaring "
            "side, whose own metadata is read for a constraint on counterpart, so "
            "swapping the two arguments asks a different question. Under the two runtime "
            "rules the kind of target fixes the declaring side instead and either "
            "position reads the same; relation.direction reports which reading was used."
        ),
        "counterpart": (
            "Second side of the pair: one exact release, given as namespace, name and "
            "version. Under the pypi -> pypi and npm -> npm rules this is the side the "
            "subject's declaration is tested against, not a second question about its "
            "own metadata. Under the two runtime rules the kind of target fixes the "
            "declaring side, so either position reads the same."
        ),
    },
    "get_compatibility_context": {
        "target": (
            "The one exact release whose declared constraints are returned, given as "
            "namespace, name and version. Nothing is compared against it and no verdict "
            "is reached, so there is no declaring side to choose and no argument order "
            "to get wrong."
        ),
    },
}


@dataclass(frozen=True, slots=True)
class DescriptionElement:
    """One mandated element of a tool description, plus how to detect it.

    ``probes`` are lowercase substrings, because a contract test can only check presence
    and relative position, not intent. They are deliberately phrase-level: single words
    such as "order" would also match unrelated prose and make the check meaningless.
    """

    name: Literal["question", "when_to_call", "argument_order", "unknown_semantics"]
    probes: tuple[str, ...]


REQUIRED_ELEMENTS: Final[tuple[DescriptionElement, ...]] = (
    DescriptionElement(name="question", probes=("?", "exact release")),
    DescriptionElement(
        name="when_to_call",
        probes=("call this", "do not call it", "version range", "codebase"),
    ),
    DescriptionElement(
        name="argument_order",
        probes=("order", "declaring side", "relation.direction", "kind of target"),
    ),
    DescriptionElement(
        name="unknown_semantics",
        probes=(
            "unknown is a normal result",
            "not an error",
            "retry",
            "limitations",
            "sources_checked",
        ),
    ),
)
