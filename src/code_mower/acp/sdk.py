"""Optional official `agent-client-protocol` Python SDK inspection helpers.

Code Mower keeps its base installation dependency-minimal (`PyYAML` and
`packaging` only). The official `agent-client-protocol` Python SDK is declared
under the optional `code-mower[acp]` extra (`agent-client-protocol>=1.0.0,<2`)
and inspected lazily without requiring network access or breaking base installs.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
from typing import Any

from .errors import AcpConfigError

ACP_SDK_EXTRA = "acp"
ACP_SDK_PACKAGE = "agent-client-protocol"
ACP_SDK_MODULE = "acp"
ACP_SDK_REQUIREMENT = "agent-client-protocol>=1.0.0,<2"


def acp_sdk_info() -> dict[str, Any]:
    """Return privacy-safe installation metadata for the optional ACP Python SDK."""

    try:
        version = importlib.metadata.version(ACP_SDK_PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return {
            "installed": False,
            "package": ACP_SDK_PACKAGE,
            "extra": ACP_SDK_EXTRA,
            "requirement": ACP_SDK_REQUIREMENT,
            "version": "",
        }
    try:
        spec = importlib.util.find_spec(ACP_SDK_MODULE)
    except (ImportError, ValueError):
        spec = None
    if spec is None:
        return {
            "installed": False,
            "package": ACP_SDK_PACKAGE,
            "extra": ACP_SDK_EXTRA,
            "requirement": ACP_SDK_REQUIREMENT,
            "version": "",
        }
    return {
        "installed": True,
        "package": ACP_SDK_PACKAGE,
        "extra": ACP_SDK_EXTRA,
        "requirement": ACP_SDK_REQUIREMENT,
        "version": version,
    }


def validate_with_sdk_schema(
    model_name: str,
    payload: dict[str, Any],
    *,
    require_sdk: bool = False,
) -> bool:
    """Validate an ACP JSON-RPC payload with `acp.schema` if `[acp]` is installed.

    Returns ``True`` when validated by the installed official SDK model, and
    ``False`` when the optional SDK is absent and ``require_sdk`` is ``False``.
    Raises ``AcpConfigError`` if ``require_sdk`` is ``True`` and the extra is
    not installed, or if SDK schema validation rejects the payload.
    """

    info = acp_sdk_info()
    if not info["installed"]:
        if require_sdk:
            raise AcpConfigError(
                f"install code-mower[{ACP_SDK_EXTRA}] ({ACP_SDK_REQUIREMENT}) "
                "to enable official ACP SDK schema validation"
            )
        return False
    try:
        schema_module = importlib.import_module(f"{ACP_SDK_MODULE}.schema")
    except (ImportError, AttributeError) as exc:
        if require_sdk:
            raise AcpConfigError(
                f"ACP SDK module '{ACP_SDK_MODULE}.schema' is unavailable: {exc}"
            ) from exc
        return False
    model_cls = getattr(schema_module, model_name, None)
    if model_cls is None:
        raise AcpConfigError(f"ACP SDK schema model not found: {model_name}")
    validator = getattr(model_cls, "model_validate", None)
    if not callable(validator):
        raise AcpConfigError(f"ACP SDK model {model_name} has no model_validate()")
    try:
        validator(payload)
    except Exception as exc:  # pragma: no cover - depends on optional SDK
        raise AcpConfigError(
            f"ACP SDK schema validation failed for {model_name}: {exc}"
        ) from exc
    return True
