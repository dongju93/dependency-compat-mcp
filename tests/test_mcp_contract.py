"""The MCP surface, checked against 02 and 04 through a real in-memory client.

Reading the models is not enough here. What a caller sees is whatever the SDK advertises
and returns, so these tests go through ``Client(server)`` and assert on the wire shapes:
the published ``inputSchema``, the published ``outputSchema``, the structured result, and
which failures arrive as tool errors rather than as an ``unknown`` verdict.
"""

import json
from typing import Any

import pytest
from mcp import Client
from mcp.server import MCPServer
from mcp_types import TextContent

from dependency_compat_mcp.descriptions import (
    ARGUMENT_DESCRIPTIONS,
    CHECK_COMPATIBILITY_DESCRIPTION,
    GET_COMPATIBILITY_CONTEXT_DESCRIPTION,
    REQUIRED_ELEMENTS,
)
from dependency_compat_mcp.domain.diagnostics import NOTICE_DETAILS
from dependency_compat_mcp.domain.errors import InvariantViolation
from dependency_compat_mcp.server import PROTOCOL_VERSION, build_server
from tests.conftest import FakeFetcher, build_service, pypi_release, pypi_url

DJANGO = pypi_release("Django", "5.2", requires_python=">=3.10,<3.14")


@pytest.fixture
def server() -> MCPServer:
    fetcher = FakeFetcher(payloads={pypi_url("django", "5.2"): DJANGO})
    return build_server(build_service(fetcher))


def _tool(tools: list[Any], name: str) -> Any:
    return next(tool for tool in tools if tool.name == name)


def _resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        node = schema["$defs"][node["$ref"].rsplit("/", 1)[-1]]
    return node


def _refs(node: Any) -> Any:
    """Every ``$ref`` reachable from ``node``, so "there is none" can be asserted."""
    if isinstance(node, dict):
        if isinstance(node.get("$ref"), str):
            yield node["$ref"]
        for value in node.values():
            yield from _refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _refs(value)


# --------------------------------------------------------------------------------------
# Protocol
# --------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_in_memory_client_is_served_the_protocol_01_fixed(
    server: MCPServer,
) -> None:
    """The in-memory leg of 01's three completion criteria, pinned to a revision.

    ``Client`` picks the protocol by probing, so this asserts what the other tests in this
    file are implicitly running on. Without it they would keep passing on whatever the SDK
    negotiated, which is how a 2025 connection stayed invisible here before.
    """
    async with Client(server) as client:
        assert client.protocol_version == PROTOCOL_VERSION


def test_the_server_refuses_to_build_if_the_sdk_widens_the_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new revision in a future SDK is 01's decision, not a silent one.

    ``server/discover`` advertises the SDK's list while the middleware enforces the pinned
    constant. Letting those drift would advertise a revision the server then refuses, so the
    disagreement is a start-up failure, for the reason this server prefers throughout:
    better a server that will not boot than one serving a
    contract it does not honour.
    """
    monkeypatch.setattr(
        "dependency_compat_mcp.server.MODERN_PROTOCOL_VERSIONS",
        (PROTOCOL_VERSION, "2027-01-01"),
    )
    fetcher = FakeFetcher(payloads={})
    with pytest.raises(InvariantViolation, match=PROTOCOL_VERSION):
        build_server(build_service(fetcher))


# --------------------------------------------------------------------------------------
# tools/list
# --------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_only_the_two_documented_tools_are_advertised(server: MCPServer) -> None:
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    assert sorted(tool.name for tool in tools) == [
        "check_compatibility",
        "get_compatibility_context",
    ]


@pytest.mark.anyio
async def test_both_tools_are_advertised_as_read_only_lookups(
    server: MCPServer,
) -> None:
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        assert tool.annotations is not None, tool.name
        assert tool.annotations.model_dump(exclude_none=True) == {
            "read_only_hint": True,
            "destructive_hint": False,
            "idempotent_hint": True,
            "open_world_hint": True,
        }, tool.name


@pytest.mark.anyio
async def test_no_resources_or_prompts_are_advertised(server: MCPServer) -> None:
    """01: this server publishes no documents of its own, so it advertises none.

    Advertising a capability that is not implemented would enlarge the state space both
    sides have to handle for nothing.
    """
    async with Client(server) as client:
        assert client.server_capabilities is not None
        assert client.server_capabilities.resources is None
        assert client.server_capabilities.prompts is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("check_compatibility", ["subject", "counterpart"]),
        ("get_compatibility_context", ["target"]),
    ],
)
async def test_input_schema_matches_02(
    server: MCPServer, tool_name: str, arguments: list[str]
) -> None:
    async with Client(server) as client:
        schema = _tool((await client.list_tools()).tools, tool_name).input_schema

    assert schema["type"] == "object"
    assert sorted(schema["required"]) == sorted(arguments)
    assert sorted(schema["properties"]) == sorted(arguments)
    # 02 rejects undefined fields at the top level too, and the advertised schema has to
    # say so or a caller cannot know before trying.
    assert schema["additionalProperties"] is False

    for argument in arguments:
        target = _resolve(schema, schema["properties"][argument])
        assert target["additionalProperties"] is False
        assert sorted(target["required"]) == ["name", "namespace", "version"]
        assert (
            target["properties"]["namespace"]["pattern"] == r"^[a-z][a-z0-9_-]{0,31}$"
        )
        assert target["properties"]["namespace"]["maxLength"] == 32
        assert target["properties"]["name"]["maxLength"] == 200
        assert target["properties"]["version"]["maxLength"] == 100
        assert (
            "python 3.13.7 or node 22.11.0"
            in target["properties"]["version"]["description"]
        )
        for field in ("namespace", "name", "version"):
            assert target["properties"][field]["minLength"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("check_compatibility", ["subject", "counterpart"]),
        ("get_compatibility_context", ["target"]),
    ],
)
async def test_every_argument_describes_itself_without_ref_resolution(
    server: MCPServer, tool_name: str, arguments: list[str]
) -> None:
    """01: a caller may not resolve ``$ref``, so nothing it needs may hide behind one.

    Pydantic publishes a model-typed argument as a bare reference, which leaves the
    property with no ``type`` and no ``description`` at all - a client rendering the
    parameter list has literally nothing to show. The type and the argument's role have to
    be on the property itself.
    """
    async with Client(server) as client:
        schema = _tool((await client.list_tools()).tools, tool_name).input_schema

    assert next(_refs(schema), None) is None, "no $ref survives in the input schema"
    assert "$defs" not in schema, "$defs is dead once every argument is inlined"

    for argument in arguments:
        published = schema["properties"][argument]
        assert published["type"] == "object"
        # The role, not the shared model docstring: the two sides must read differently.
        assert published["description"] == ARGUMENT_DESCRIPTIONS[tool_name][argument]
        # The fields keep their own constraints and text through the inlining.
        for field in ("namespace", "name", "version"):
            assert published["properties"][field]["type"] == "string"
            assert published["properties"][field]["description"]

    if len(arguments) == 2:
        subject, counterpart = (schema["properties"][name] for name in arguments)
        assert subject["description"] != counterpart["description"]
        # Inlined copies, not one shared node: editing one must not edit the other.
        assert subject["properties"] is not counterpart["properties"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name", ["check_compatibility", "get_compatibility_context"]
)
async def test_a_notice_detail_is_described_for_every_code_that_sets_one(
    server: MCPServer, tool_name: str
) -> None:
    """`detail` means something different per code, and the schema is where a client
    learns which: a wheel list, a platform field, a verbatim range, a publisher's text."""
    async with Client(server) as client:
        schema = _tool((await client.list_tools()).tools, tool_name).output_schema

    assert schema is not None
    description = schema["$defs"]["NoticeOut"]["properties"]["detail"]["description"]
    for code, meaning in NOTICE_DETAILS.items():
        line = next(line for line in description.splitlines() if code in line)
        assert line.endswith(f": {meaning}.")


@pytest.mark.anyio
async def test_check_output_schema_is_the_three_variant_sum_type(
    server: MCPServer,
) -> None:
    async with Client(server) as client:
        schema = _tool(
            (await client.list_tools()).tools, "check_compatibility"
        ).output_schema

    assert schema is not None
    assert schema["discriminator"]["propertyName"] == "verdict"
    assert sorted(schema["discriminator"]["mapping"]) == [
        "supported",
        "unknown",
        "unsupported",
    ]

    variants = {
        name: definition
        for name, definition in schema["$defs"].items()
        if name.endswith("Result")
    }
    supported = variants["SupportedResult"]
    unknown = variants["UnknownResult"]
    # 04: reason and verdict_evidence_ids never coexist, and the schema is where that is
    # guaranteed rather than merely intended.
    assert "verdict_evidence_ids" in supported["required"]
    assert "reason" not in supported["properties"]
    assert "reason" in unknown["required"]
    assert "verdict_evidence_ids" not in unknown["properties"]
    assert supported["properties"]["verdict_evidence_ids"]["minItems"] == 1

    # Only the open verdict can name what left it open.
    assert "decision_causes" in unknown["properties"]
    assert "decision_causes" not in supported["properties"]
    causes = schema["$defs"]["ConditionalClaimOut"]
    # A cause's condition is the two-marker union, not the wider condition union: a
    # conditional claim guarded by nothing in particular has no schema to express it.
    assert causes["properties"]["condition"]["$ref"].endswith("MarkerGuardOut")
    # The published enums are the domain's own closed sets, reached by $ref rather than
    # restated in the model - so the schema cannot drift from what the server produces.
    assert sorted(schema["$defs"]["GuardKind"]["enum"]) == [
        "environment_marker",
        "extra_marker",
    ]
    assert sorted(schema["$defs"]["OtherUnprovenKind"]["enum"]) == [
        "claim_outside_range",
        "declared_without_range",
        "lifecycle_unavailable",
        "release_order_unavailable",
        "stale_lower_bound",
        "tier_c_only",
        "uncomparable_claim",
    ]
    # `release_order_unavailable` belongs to the plain variant on purpose: it is the open
    # ceiling with no way forward, and `OpenUpperBoundOut`'s `next_actions` would tell a
    # caller to re-ask a question that returns this same cause every time.
    assert "release_order_unavailable" not in str(
        schema["$defs"]["OpenUpperBoundOut"]["properties"]["kind"]
    )
    open_upper_bound = schema["$defs"]["OpenUpperBoundOut"]
    next_actions = open_upper_bound["properties"]["next_actions"]
    # At most one action: it is withdrawn only when the registry names the declaring
    # release itself as its latest, so there is no newer release to send the caller to.
    assert next_actions["maxItems"] == 1
    assert next_actions["items"]["const"] == "check_newer_declaring_release"
    assert "next_actions" in open_upper_bound["required"]
    latest = open_upper_bound["properties"]["latest_declaring_version"]
    assert "latest_declaring_version" not in open_upper_bound["required"]
    assert {"type": "string"} in latest["anyOf"]
    assert (
        schema["$defs"]["UnprovenClaimOut"]["properties"]["evidence_ids"]["minItems"]
        == 1
    )


@pytest.mark.anyio
async def test_a_source_check_names_the_release_it_was_made_for(
    server: MCPServer,
) -> None:
    """Without the target, two lookups of one registry collapse into one unreadable row."""
    async with Client(server) as client:
        schema = _tool(
            (await client.list_tools()).tools, "check_compatibility"
        ).output_schema

    check = schema["$defs"]["SourceCheckOut"]
    for field in ("source", "target", "role", "required", "outcome"):
        assert field in check["required"], field
    assert sorted(schema["$defs"]["LookupRole"]["enum"]) == [
        "declared_about",
        "declaring",
    ]


@pytest.mark.anyio
async def test_a_context_constraint_publishes_its_condition(server: MCPServer) -> None:
    async with Client(server) as client:
        schema = _tool(
            (await client.list_tools()).tools, "get_compatibility_context"
        ).output_schema

    constraint = schema["$defs"]["ConstraintOut"]
    assert "condition" in constraint["required"]
    condition = schema["$defs"]["ConditionOut"]
    assert condition["discriminator"]["propertyName"] == "kind"
    assert sorted(condition["discriminator"]["mapping"]) == [
        "decided_marker",
        "environment_marker",
        "extra_marker",
        "unconditional",
    ]


@pytest.mark.anyio
async def test_context_output_schema_is_the_two_variant_sum_type(
    server: MCPServer,
) -> None:
    async with Client(server) as client:
        schema = _tool(
            (await client.list_tools()).tools, "get_compatibility_context"
        ).output_schema

    assert schema is not None
    assert schema["discriminator"]["propertyName"] == "availability"
    for name in ("ContextAvailableResult", "ContextUnknownResult"):
        variant = schema["$defs"][name]
        assert "constraints" in variant["required"]
        assert "sources_checked" in variant["required"]
        # Declared on both variants, so "no lifecycle" is a null a caller can read rather
        # than a key whose absence it has to interpret.
        assert "lifecycle" in variant["required"]
        # The curated tier is gone, and so is the field that described how deep it went.
        assert "depth" not in variant["properties"]
        assert "changes" not in variant["properties"]
    assert "reason" in schema["$defs"]["ContextUnknownResult"]["required"]
    assert "reason" not in schema["$defs"]["ContextAvailableResult"]["properties"]


@pytest.mark.anyio
async def test_the_lifecycle_end_of_life_is_published_as_a_three_variant_sum_type(
    server: MCPServer,
) -> None:
    """The three states a runtime's end of life can be in, kept apart on the wire.

    "Upstream announced no date" and "the schedule could not be read" are the distinction
    the domain refuses to collapse, so a nullable date here would undo it at the boundary.
    """
    async with Client(server) as client:
        schema = _tool(
            (await client.list_tools()).tools, "get_compatibility_context"
        ).output_schema

    lifecycle = schema["$defs"]["LifecycleOut"]["properties"]
    # The advertised precision has to be the emitted one: a `date-time` here would promise
    # a time of day no official document publishes.
    assert lifecycle["released_at"]["format"] == "date"

    eol = schema["$defs"]["EolOut"]
    assert eol["discriminator"]["propertyName"] == "status"
    assert sorted(eol["discriminator"]["mapping"]) == [
        "published",
        "unavailable",
        "unpublished",
    ]
    assert "at" not in schema["$defs"]["EolUnpublishedOut"]["properties"]


@pytest.mark.anyio
async def test_relation_is_a_sum_type_with_no_invented_declaring(
    server: MCPServer,
) -> None:
    async with Client(server) as client:
        schema = _tool(
            (await client.list_tools()).tools, "check_compatibility"
        ).output_schema

    unsupported = schema["$defs"]["UnsupportedRelationOut"]
    for absent in ("rule", "direction", "declaring", "declared_about"):
        assert absent not in unsupported["properties"]


@pytest.mark.anyio
async def test_descriptions_are_the_pinned_constants(server: MCPServer) -> None:
    """02 makes the description part of the interface, so it is compared, not sampled."""
    async with Client(server) as client:
        tools = (await client.list_tools()).tools

    assert (
        _tool(tools, "check_compatibility").description
        == CHECK_COMPATIBILITY_DESCRIPTION
    )
    assert (
        _tool(tools, "get_compatibility_context").description
        == GET_COMPATIBILITY_CONTEXT_DESCRIPTION
    )
    for tool in tools:
        lowered = (tool.description or "").lower()
        for element in REQUIRED_ELEMENTS:
            assert any(probe in lowered for probe in element.probes), (
                f"{tool.name} description is missing the {element.name} element"
            )


# --------------------------------------------------------------------------------------
# tools/call
# --------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_structured_output_is_returned_unwrapped(server: MCPServer) -> None:
    """`RootModel` keeps the response at the top level instead of nesting it under `result`."""
    async with Client(server) as client:
        result = await client.call_tool(
            "check_compatibility",
            {
                "subject": {"namespace": "pypi", "name": "django", "version": "5.2"},
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
            },
        )

    assert result.is_error is False
    structured = result.structured_content
    assert structured is not None
    assert structured["verdict"] == "supported"
    assert "result" not in structured
    # The text block must be the same facts, not a second, looser telling of them - so
    # it is compared whole rather than sampled at one key.
    block = result.content[0]
    assert isinstance(block, TextContent)
    assert json.loads(block.text) == structured


@pytest.mark.anyio
async def test_every_diagnostic_array_is_present_even_when_empty(
    server: MCPServer,
) -> None:
    """04: "absent field" and "checked, nothing found" must not look the same."""
    async with Client(server) as client:
        result = await client.call_tool(
            "check_compatibility",
            {
                "subject": {"namespace": "pypi", "name": "django", "version": "5.2"},
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
            },
        )
    structured = result.structured_content
    for key in ("evidence", "notices", "limitations", "sources_checked"):
        assert key in structured
        assert isinstance(structured[key], list)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        pytest.param(
            {
                "subject": {"namespace": "pypi", "name": "django", "version": "5.2"},
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
                "repository_path": "/workspace/project",
            },
            "an undefined top-level field",
            id="undefined-top-level-field",
        ),
        pytest.param(
            {
                "subject": {
                    "namespace": "pypi",
                    "name": "django",
                    "version": "5.2",
                    "extra": 1,
                },
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
            },
            "an undefined nested field",
            id="undefined-nested-field",
        ),
        pytest.param(
            {"subject": {"namespace": "pypi", "name": "django", "version": "5.2"}},
            "a missing required argument",
            id="missing-argument",
        ),
        pytest.param(
            {
                "subject": {"namespace": "maven", "name": "guava", "version": "33.0"},
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
            },
            "an unregistered namespace",
            id="unregistered-namespace",
        ),
        pytest.param(
            {
                "subject": {"namespace": "runtime", "name": "ruby", "version": "3.3.0"},
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
            },
            "an unregistered runtime",
            id="unregistered-runtime",
        ),
        pytest.param(
            {
                "subject": {
                    "namespace": "pypi",
                    "name": "django",
                    "version": ">=5.0,<6.0",
                },
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
            },
            "a version range",
            id="version-range",
        ),
        pytest.param(
            {
                "subject": {"namespace": "pypi", "name": "django", "version": "5.2"},
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13",
                },
            },
            "a Python runtime version without a patch component",
            id="python-runtime-without-patch",
        ),
        pytest.param(
            {
                "subject": {"namespace": "npm", "name": "react", "version": "v19.1.1"},
                "counterpart": {
                    "namespace": "runtime",
                    "name": "node",
                    "version": "22.17.0",
                },
            },
            "a non-canonical version the server refuses to rewrite",
            id="non-canonical-version",
        ),
        pytest.param(
            {
                "subject": {
                    "namespace": "pypi",
                    "name": "django",
                    "version": "5.2",
                    "environment": {"python_version": "3.12"},
                },
                "counterpart": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
            },
            "an environment that names another Python than the runtime",
            id="environment-contradicts-runtime",
        ),
    ],
)
async def test_contract_violations_are_tool_errors_not_unknown_verdicts(
    server: MCPServer, arguments: dict[str, Any], reason: str
) -> None:
    """04's boundary: a bad request fails, a hard question returns `unknown`."""
    async with Client(server) as client:
        result = await client.call_tool("check_compatibility", arguments)

    assert result.is_error is True, f"{reason} must be a tool error"
    assert result.structured_content is None


@pytest.mark.anyio
async def test_an_unanswerable_question_is_a_normal_result(server: MCPServer) -> None:
    async with Client(server) as client:
        result = await client.call_tool(
            "check_compatibility",
            {
                "subject": {
                    "namespace": "runtime",
                    "name": "python",
                    "version": "3.13.0",
                },
                "counterpart": {
                    "namespace": "runtime",
                    "name": "node",
                    "version": "22.17.0",
                },
            },
        )

    assert result.is_error is False
    assert result.structured_content["verdict"] == "unknown"
    assert result.structured_content["reason"] == "relation_not_supported"


@pytest.mark.anyio
async def test_context_tool_round_trips(server: MCPServer) -> None:
    async with Client(server) as client:
        result = await client.call_tool(
            "get_compatibility_context",
            {"target": {"namespace": "pypi", "name": "django", "version": "5.2"}},
        )

    assert result.is_error is False
    structured = result.structured_content
    assert structured["availability"] == "available"
    assert structured["lifecycle"] is None


@pytest.mark.anyio
async def test_a_runtime_context_round_trips_with_its_lifecycle(
    server: MCPServer,
) -> None:
    """The namespace that used to be answerable in only one of the two tools."""
    async with Client(server) as client:
        result = await client.call_tool(
            "get_compatibility_context",
            {"target": {"namespace": "runtime", "name": "python", "version": "3.8.0"}},
        )

    assert result.is_error is False
    structured = result.structured_content
    assert structured["availability"] == "available"
    assert structured["lifecycle"] == {
        "released_at": "2019-10-14",
        "end_of_life": {"status": "published", "at": "2024-10-07"},
    }
