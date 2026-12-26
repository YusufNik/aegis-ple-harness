"""AEGIS-PLE tool registry, protocol contracts, and dispatch engine.

Defines the shared dataclasses and protocol between ``aegis.orchestrator`` and
all serve-side / task-container tools:
- ``TaskSession`` (duck-typed match for ``taskbridge.Session``)
- ``ImageBlock``, ``ToolResult``, ``ToolContext``
- ``get_tool_definitions(enable_eng_tools=True, read_only=False)``
- ``execute_tool(name, args, ctx)``

All heavy native libraries (``ifcopenshell``, ``pymupdf``, ``pdfplumber``,
``ezdxf``, ``openpyxl``, ``python-docx``, ``sympy``, ``pint``) are loaded lazily
inside the killable ``aegis.tool_worker`` subprocess so serve startup is instant
and serve-process RSS stays minimal.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any, Awaitable, Callable, Protocol


class TaskSession(Protocol):
    """Matches ``taskbridge.Session`` directly (duck-typed for unit test mocks)."""

    instruction: str
    workdir: str
    limits: dict[str, Any]
    mcp_servers: list[dict[str, Any]]
    final_message: str

    def time_left(self) -> float | None: ...

    async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]: ...

    async def read_file(self, path: str) -> bytes: ...

    async def write_file(
        self, path: str, data: bytes | str, append: bool = False
    ) -> int: ...

    async def http(
        self,
        url: str,
        method: str = "POST",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        timeout_sec: int = 120,
    ) -> dict[str, Any]: ...

    async def log(self, text: str) -> None: ...

    async def usage(
        self,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
    ) -> None: ...


@dataclasses.dataclass(frozen=True)
class ImageBlock:
    """Base64-encoded image attachment returned to multimodal VLMs."""

    data_b64: str  # standard base64 PNG/JPEG/GIF/WEBP (<= 4 MiB decoded)
    mime_type: str  # "image/png" | "image/jpeg" | "image/gif" | "image/webp"
    label: str = ""  # e.g., "page 3 crop [0.0,0.0,0.5,0.5]"


@dataclasses.dataclass
class ToolResult:
    """Unified return payload for every tool execution."""

    text: str
    images: list[ImageBlock] = dataclasses.field(default_factory=list)
    is_error: bool = False
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class ToolContext:
    """Execution context supplied by the orchestrator for each tool call."""

    session: TaskSession
    workdir: str  # default session.workdir
    finish_margin_sec: float = 180.0  # bash timeout capped to (time_left - finish_margin_sec)
    read_only: bool = False  # True for Planner/Verifier: reject write_file/edit_file
    max_text_chars: int = 30_000  # head/tail clip budget
    scratch_dir: str = "/tmp"  # serve-side writable scratch (1 GB cap in serve container)


# Import lightweight tool modules (all heavy native libs are imported lazily inside worker funcs).
from aegis.tools import (  # noqa: E402
    cad_bim,
    office_audit,
    pdf_vision,
    reconcile_audit,
    register_audit,
    workspace,
)

ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]

_WRITE_TOOLS = frozenset({"write_file", "edit_file"})

_CORE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    *workspace.TOOL_SCHEMAS,
]

_ENG_TOOL_SCHEMAS: list[dict[str, Any]] = [
    *pdf_vision.TOOL_SCHEMAS,
    *cad_bim.TOOL_SCHEMAS,
    *office_audit.TOOL_SCHEMAS,
    *register_audit.TOOL_SCHEMAS,
    *reconcile_audit.TOOL_SCHEMAS,
]

_DISPATCH: dict[str, ToolHandler] = {
    **workspace.TOOL_HANDLERS,
    **pdf_vision.TOOL_HANDLERS,
    **cad_bim.TOOL_HANDLERS,
    **office_audit.TOOL_HANDLERS,
    **register_audit.TOOL_HANDLERS,
    **reconcile_audit.TOOL_HANDLERS,
}

try:
    import taskbridge as _taskbridge

    _CANCELLED_TYPES: tuple[type[BaseException], ...] = (
        asyncio.CancelledError,
        _taskbridge.Cancelled,
    )
except Exception:  # pragma: no cover - fallback when taskbridge is not on sys.path
    _CANCELLED_TYPES = (asyncio.CancelledError,)


def _is_cancellation(exc: BaseException) -> bool:
    if isinstance(exc, _CANCELLED_TYPES):
        return True
    cls = type(exc)
    return cls.__name__ == "Cancelled" and cls.__module__.endswith("taskbridge")


def get_tool_definitions(
    enable_eng_tools: bool = True,
    read_only: bool = False,
) -> list[dict[str, Any]]:
    """Return OpenAI Chat Completions function tool schemas.

    Args:
        enable_eng_tools: Include serve-side deterministic engineering tools.
        read_only: Omit mutating workspace tools (``write_file``, ``edit_file``).
    """
    schemas: list[dict[str, Any]] = []
    for schema in _CORE_TOOL_SCHEMAS:
        name = schema["function"]["name"]
        if read_only and name in _WRITE_TOOLS:
            continue
        schemas.append(schema)
    if enable_eng_tools:
        schemas.extend(_ENG_TOOL_SCHEMAS)
    return schemas


async def execute_tool(
    name: str,
    args: dict[str, Any] | None,
    ctx: ToolContext,
) -> ToolResult:
    """Execute a registered tool safely and enforce read-only & clipping budgets.

    Never raises ``TaskError``, ``ValueError``, ``KeyError``, or ``OSError``;
    returns ``ToolResult(is_error=True)`` instead. Always propagates
    ``asyncio.CancelledError`` and ``taskbridge.Cancelled``.
    """
    if ctx.read_only and name in _WRITE_TOOLS:
        return ToolResult(
            text=f"error: tool '{name}' is disabled in read-only mode",
            is_error=True,
            metadata={"tool": name, "blocked_read_only": True},
        )

    handler = _DISPATCH.get(name)
    if handler is None:
        available = sorted(_DISPATCH.keys())
        return ToolResult(
            text=f"error: unknown tool '{name}'. Available tools: {', '.join(available)}",
            is_error=True,
            metadata={"tool": name},
        )

    parsed_args: dict[str, Any]
    if args is None:
        parsed_args = {}
    elif isinstance(args, str):
        try:
            loaded = json.loads(args)
            if not isinstance(loaded, dict):
                return ToolResult(
                    text=f"error: tool '{name}' arguments must be a JSON object",
                    is_error=True,
                    metadata={"tool": name},
                )
            parsed_args = loaded
        except json.JSONDecodeError as exc:
            return ToolResult(
                text=f"error: invalid JSON arguments for '{name}': {exc}",
                is_error=True,
                metadata={"tool": name},
            )
    elif isinstance(args, dict):
        parsed_args = args
    else:
        return ToolResult(
            text=f"error: tool '{name}' arguments must be a dict, got {type(args).__name__}",
            is_error=True,
            metadata={"tool": name},
        )

    try:
        result = await handler(parsed_args, ctx)
    except BaseException as exc:
        if _is_cancellation(exc):
            raise
        if isinstance(exc, Exception):
            return ToolResult(
                text=f"error: {name} failed ({type(exc).__name__}): {exc}",
                is_error=True,
                metadata={"tool": name, "error_type": type(exc).__name__},
            )
        raise

    if ctx.max_text_chars > 0 and len(result.text) > ctx.max_text_chars:
        clipped, was_clipped = workspace.clip_text(result.text, ctx.max_text_chars)
        result.text = clipped
        if was_clipped:
            result.metadata["text_clipped"] = True
    return result


__all__ = [
    "ImageBlock",
    "TaskSession",
    "ToolContext",
    "ToolResult",
    "execute_tool",
    "get_tool_definitions",
]
