"""The public tool input models (02).

The JSON Schema in 02 is the contract; these models exist to express it. Where the SDK's
convenience and the document disagree, the document wins - hence the explicit
``pattern``/``minLength``/``maxLength`` and ``extra="forbid"`` rather than whatever a
looser Python signature would have produced.

Note that ``extra="forbid"`` here covers the *nested* object only. The top-level argument
object is guarded by :mod:`dependency_compat_mcp.server`'s boundary middleware, because
the SDK builds the top-level arguments model itself.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from dependency_compat_mcp.domain.targets import (
    ENVIRONMENT_VARIABLES,
    MAX_EXTRAS,
    MAX_NAME_LENGTH,
    MAX_NAMESPACE_LENGTH,
    MAX_VERSION_LENGTH,
    NAMESPACE_PATTERN,
    Target,
    parse_target,
)

__all__ = ["TargetInput"]


class TargetInput(BaseModel):
    """One comparison target: ``namespace + name + exact version``."""

    model_config = ConfigDict(extra="forbid")

    namespace: Annotated[
        str,
        Field(
            min_length=1,
            max_length=MAX_NAMESPACE_LENGTH,
            pattern=NAMESPACE_PATTERN,
            description=(
                "Name space that decides how name and version are interpreted. "
                "Registered values: pypi, npm, runtime."
            ),
        ),
    ]
    name: Annotated[
        str,
        Field(
            min_length=1,
            max_length=MAX_NAME_LENGTH,
            description=(
                "Package or runtime name, spelled with the grammar of its namespace. "
                "Under runtime only python and node are registered."
            ),
        ),
    ]
    version: Annotated[
        str,
        Field(
            min_length=1,
            max_length=MAX_VERSION_LENGTH,
            description=(
                "One exact release. Ranges, wildcards and unions such as '>=3.10,<3.14', "
                "'^19' or '1.x' are rejected. Runtime targets require a complete release "
                "including the patch component, for example python 3.13.7 or node 22.11.0. "
                "When a runtime is known only as a release line such as 3.13 or 22, that "
                "is a question about a line rather than a release: call "
                "get_compatibility_context on the package instead, which returns the "
                "declared constraint verbatim for the line to be compared against."
            ),
        ),
    ]

    extras: Annotated[
        list[str] | None,
        Field(
            default=None,
            max_length=MAX_EXTRAS,
            description=(
                "PyPI only: the extras the install selects, as in pip install "
                "fastapi[standard]==0.115.6 -> ['standard']. Requirements guarded by "
                "extra == '...' are then settled as pip settles them: those for a "
                "selected extra apply, the rest do not. An empty list means a plain "
                "install. Leave it out when the extras are not known; such requirements "
                "then stay conditional. Only the declaring side's extras are read."
            ),
        ),
    ] = None
    environment: Annotated[
        dict[str, str] | None,
        Field(
            default=None,
            max_length=len(ENVIRONMENT_VARIABLES),
            description=(
                "PyPI: PEP 508 environment values of the install, for example "
                "{'python_version': '3.12', 'sys_platform': 'linux'}. Requirements whose "
                "environment marker compares a stated value are settled as pip settles "
                "them; comparisons on values left out stay open. Accepted keys: "
                + ", ".join(ENVIRONMENT_VARIABLES)
                + ". python_version is filled from python_full_version when only the "
                "latter is given, and sys_platform, platform_system and os_name, or "
                "the two implementation names, fill each other. Only the declaring side's environment is read; it "
                "applies to the whole install, so a stated Python is also checked "
                "against both releases' Requires-Python and wheels, and a stated "
                "sys_platform or platform_machine narrows the wheels counted. Against "
                "runtime:python the runtime is the interpreter, and an environment "
                "naming another Python is refused. npm: the platform of the install in "
                "npm's own --os, --cpu and --libc names, for example {'os': 'linux', "
                "'cpu': 'x64'}, with values as Node reports them (win32, darwin; x64, "
                "arm64; glibc, musl). A release whose os, cpu or libc fields refuse it "
                "is noticed, as npm refuses it there with EBADPLATFORM. Runtime "
                "targets take no environment."
            ),
        ),
    ] = None

    def parse(self) -> Target:
        """Promote this DTO to the domain sum type, or raise ``InputError``."""
        return parse_target(
            self.namespace, self.name, self.version, self.extras, self.environment
        )
