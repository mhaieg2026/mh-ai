"""The tool layer: specs, adapters and the registry the agent loop calls."""

from .registry import (  # noqa: F401
    ToolRegistry,
    ToolResult,
    ToolSpec,
    fatal,
    ok,
    register_default_tools,
    retryable,
    unknown,
)

__all__ = [
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "fatal",
    "ok",
    "register_default_tools",
    "retryable",
    "unknown",
]
