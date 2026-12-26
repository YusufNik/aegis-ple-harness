"""Hybrid Streamable-HTTP MCP client with Phase-0 World Discovery & auth recovery."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import re
from typing import Any

from aegis.tools.workspace import encode_image_for_vlm
import taskbridge

MCP_TOOL_RESULT_MAX_CHARS = 30_000
SCHEMA_ECHO_MAX_CHARS = 2_000
MAX_DISCOVERY_PROBES = 8
DISCOVERY_SNIPPET_CHARS = 1_200
DISCOVERY_TOTAL_CHARS = 8_000
MCP_HANDSHAKE_TIMEOUT_SEC = 25.0

AUTH_ERROR_RE = re.compile(
    r"\b(401|403|unauthenticated|unauthorized|invalid.?token|auth(?:entication)?"
    r"\s+(?:failed|required|error)|forbidden)\b",
    re.I,
)
TRANSIENT_START_RE = re.compile(
    r"\b(502|503|504|temporarily unavailable|connection reset|timed out)\b",
    re.I,
)
SESSION_EXPIRED_RE = re.compile(
    r"\b(404|410|session\s+(?:not\s+found|expired|invalid))\b",
    re.I,
)
# Strictly read-only, zero-required-arg discovery tool names
READONLY_DISCOVERY_RE = re.compile(
    r"^(?:list|get|fetch|show|whoami|current_user|status)"
    r"(?:_(?:projects|work_packages|issues|tasks|pages|wiki|wiki_pages|emails"
    r"|messages|inbox|mail|folders|files|channels|users|meetings|events"
    r"|calendar|boards|registers|documents|sites|spaces|info|status|me))?$",
    re.I,
)
MUTATING_VERBS = frozenset({
    "create",
    "update",
    "delete",
    "remove",
    "edit",
    "write",
    "post",
    "send",
    "put",
    "patch",
    "set",
    "add",
    "assign",
    "close",
    "approve",
    "submit",
    "upload",
    "move",
    "copy",
    "rename",
    "run",
    "exec",
    "execute",
    "modify",
    "upsert",
    "merge",
    "archive",
    "purge",
})
DISCOVERY_SKIP_TOKENS = frozenset({"secret"})


def _tokenize_tool_name(name: str) -> list[str]:
  """Splits a qualified or raw MCP tool name into lowercase word tokens."""
  raw = name.rsplit("__", 1)[-1]
  camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
  return [tok for tok in re.split(r"[^a-z0-9]+", camel_split.lower()) if tok]


def is_mutating_tool_name(name: str) -> bool:
  """Returns True iff any whole token in `name` is a mutating action verb."""
  return bool(set(_tokenize_tool_name(name)) & MUTATING_VERBS)


def is_tool_read_only(tool_def: dict[str, Any]) -> bool:
  """Determines whether an MCP tool definition is safe in `read_only=True` mode.

  Honors `annotations.readOnlyHint` when explicitly boolean; otherwise inspects
  only the raw tool name (`tool_def["name"]`, never the server name).
  """
  annotations = tool_def.get("annotations")
  if isinstance(annotations, dict) and isinstance(
      annotations.get("readOnlyHint"), bool
  ):
    return annotations["readOnlyHint"]
  return not is_mutating_tool_name(str(tool_def.get("name") or ""))

MCP_CATALOG_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "mcp_find",
            "description": (
                "Search the task's MCP tool catalog by name or keywords and "
                "return full JSON parameter schemas for matching tools."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Tool name or search keywords (e.g., 'openproject"
                            " work_packages', 'email inbox', 'wiki page')."
                        ),
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp_call",
            "description": (
                "Invoke a task MCP tool by name with JSON object arguments. "
                "Use `mcp_find` first to inspect required parameters."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Qualified MCP tool name from catalog.",
                    },
                    "arguments": {
                        "type": "object",
                        "description": "JSON object arguments for the tool.",
                    },
                },
                "required": ["name"],
            },
        },
    },
]


def _unique_tool_name(raw_name: str, taken: set[str] | dict[str, Any]) -> str:
  """Sanitizes and deduplicates a tool name to <= 64 `[A-Za-z0-9_-]` chars."""
  cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", raw_name)
  if cleaned.lower() == "web_search":
    cleaned = "mcp_search"
  candidate = cleaned[:64]
  n = 1
  while candidate in taken:
    n += 1
    suffix = f"_{n}"
    candidate = f"{cleaned[: 64 - len(suffix)]}{suffix}"
  return candidate


def _clip(text: str, limit: int) -> str:
  if len(text) <= limit:
    return text
  head = limit * 2 // 3
  return (
      f"{text[:head]}\n[... {len(text) - limit} chars truncated ...]\n"
      f"{text[-(limit - head) :]}"
  )


def _format_mcp_result(result: dict[str, Any]) -> tuple[str, list[dict[str, str]], bool]:
  """Formats an MCP `tools/call` result into `(text, images, is_error)`."""
  is_error = bool(result.get("isError"))
  parts: list[str] = []
  images: list[dict[str, str]] = []

  content = result.get("content")
  if isinstance(content, list):
    for item in content:
      if not isinstance(item, dict):
        parts.append(str(item))
        continue
      itype = item.get("type")
      if itype == "text":
        parts.append(str(item.get("text") or ""))
      elif itype == "image" and item.get("data"):
        mime = str(item.get("mimeType") or "image/png")
        if "svg" in mime.lower():
          parts.append(f"[MCP returned non-raster image ({mime}), omitted]")
          continue
        try:
          raw_bytes = base64.b64decode(str(item["data"]))
          img_block, _meta = encode_image_for_vlm(raw_bytes, label="mcp image")
          images.append({
              "data_b64": img_block.data_b64,
              "mime_type": img_block.mime_type,
              "label": img_block.label or "mcp image",
          })
          parts.append(f"[MCP returned image ({img_block.mime_type})]")
        except Exception as exc:  # pylint: disable=broad-exception-caught
          parts.append(
              f"[MCP returned unreadable image ({mime}): {type(exc).__name__}]"
          )
      elif itype == "resource" and isinstance(item.get("resource"), dict):
        res = item["resource"]
        if res.get("text"):
          parts.append(str(res["text"]))
        else:
          parts.append(json.dumps(res, ensure_ascii=False))
      else:
        parts.append(json.dumps(item, ensure_ascii=False))

  structured = result.get("structuredContent")
  if structured is not None and not parts:
    parts.append(json.dumps(structured, ensure_ascii=False))
  elif not parts and result:
    parts.append(json.dumps(result, ensure_ascii=False))

  text = "\n".join(p for p in parts if p) or "(empty MCP result)"
  return _clip(text, MCP_TOOL_RESULT_MAX_CHARS), images, is_error


@dataclasses.dataclass
class MCPServerHandle:
  """Connection wrapper around one task MCP server over WS `http`."""

  session: Any
  name: str
  url: str
  timeout_sec: int = 180
  client: taskbridge.MCPClient | None = None
  tools: list[dict[str, Any]] = dataclasses.field(default_factory=list)
  init_error: str | None = None
  auth_warning: str | None = None

  async def start(self) -> None:
    """Initializes Streamable HTTP session with 25s timeout & 1 retry on 503."""
    last_err: str | None = None
    for attempt in range(2):
      self.client = taskbridge.MCPClient(
          self.session,
          self.url,
          client="aegis-ple",
          timeout_sec=self.timeout_sec,
      )
      try:
        async def _handshake() -> list[dict[str, Any]]:
          assert self.client is not None
          await self.client.initialize()
          return await self.client.list_tools()

        self.tools = await asyncio.wait_for(
            _handshake(), timeout=MCP_HANDSHAKE_TIMEOUT_SEC
        )
        self.init_error = None
        self.auth_warning = None
        return
      except (taskbridge.Cancelled, asyncio.CancelledError):
        raise
      except Exception as exc:  # pylint: disable=broad-exception-caught
        err = (
            f"handshake timed out after {MCP_HANDSHAKE_TIMEOUT_SEC}s"
            if isinstance(exc, asyncio.TimeoutError)
            else str(exc)
        )
        last_err = err
        if attempt == 0 and TRANSIENT_START_RE.search(err):
          await asyncio.sleep(1.0)
          continue
        break

    self.init_error = last_err or "unknown MCP startup error"
    if AUTH_ERROR_RE.search(self.init_error):
      self.auth_warning = (
          f"MCP server '{self.name}' ({self.url}) returned an authentication"
          f" error during handshake ({self.init_error[:240]}). Do NOT abort:"
          " inspect workspace files, emails, environment variables, or"
          " /tmp/apps_start.log for credentials/API keys, or use alternate"
          " tools."
      )

  async def call_tool(
      self, tool_name: str, arguments: dict[str, Any]
  ) -> tuple[str, list[dict[str, str]], bool]:
    """Invokes `tool_name`, recovering gracefully from session expiry & 401s."""
    if self.client is None:
      await self.start()
      if self.client is None or self.init_error:
        return (
            f"MCP error: server '{self.name}' unavailable ({self.init_error})",
            [],
            True,
        )

    for attempt in range(2):
      try:
        res = await self.client.call_tool(tool_name, arguments)
        text, images, is_err = _format_mcp_result(res)
        if is_err and AUTH_ERROR_RE.search(text):
          text = (
              f"{text}\n[Auth recovery hint: server '{self.name}' returned an"
              " auth error. Do NOT abort the task — check credentials/tokens in"
              " workspace emails, env vars, /tmp/apps_start.log, or use"
              " alternative tools/local files.]"
          )
        return text, images, is_err
      except (taskbridge.Cancelled, asyncio.CancelledError):
        raise
      except Exception as exc:  # pylint: disable=broad-exception-caught
        err = str(exc)
        if attempt == 0 and SESSION_EXPIRED_RE.search(err):
          # Re-initialize expired Mcp-Session-Id once
          self.client.headers.pop("Mcp-Session-Id", None)
          try:
            await self.client.initialize()
            continue
          except Exception:  # pylint: disable=broad-exception-caught
            pass
        if AUTH_ERROR_RE.search(err):
          return (
              f"MCP auth error on {self.name}/{tool_name}: {err[:300]}\n"
              "[Recovery guidance: Do NOT stop or abort. Check credentials in"
              " /tmp/apps_start.log, env vars, emails, or config files, and"
              " continue solving the engineering task.]",
              [],
              True,
          )
        return f"MCP error calling {self.name}/{tool_name}: {err[:400]}", [], True
    return f"MCP error calling {self.name}/{tool_name}: exhausted retries", [], True


class MCPManager:
  """Hybrid MCP tool registry + automatic Phase-0 World Discovery."""

  def __init__(
      self,
      session: Any,
      *,
      direct_max_tools: int = 64,
      direct_max_bytes: int = 25_000,
      reserved_names: set[str] | None = None,
  ):
    self.session = session
    self.direct_max_tools = direct_max_tools
    self.direct_max_bytes = direct_max_bytes
    self.reserved_names: set[str] = set(reserved_names or ())

    self.servers: list[MCPServerHandle] = []
    # qualified_name -> (MCPServerHandle, tool_dict)
    self.tools_map: dict[str, tuple[MCPServerHandle, dict[str, Any]]] = {}
    self.mode: str = "none"  # "none" | "direct" | "catalog"
    self._exposed_tools: list[dict[str, Any]] = []
    self._prompt_section: str = ""
    self.world_discovery_report: str = ""

  async def connect_all(self) -> str:
    """Connects all task MCP servers and selects direct vs catalog mode."""
    specs = list(getattr(self.session, "mcp_servers", None) or [])
    if not specs:
      self.mode = "none"
      self._exposed_tools = []
      self._prompt_section = ""
      return ""

    taken = set(self.reserved_names)
    auth_notes: list[str] = []

    handles: list[MCPServerHandle] = []
    for idx, spec in enumerate(specs):
      if not isinstance(spec, dict) or not spec.get("url"):
        continue
      name = str(spec.get("name") or f"mcp{idx + 1}")
      handles.append(
          MCPServerHandle(session=self.session, name=name, url=str(spec["url"]))
      )

    if handles:
      await asyncio.gather(*(h.start() for h in handles))

    for handle in handles:
      self.servers.append(handle)
      if handle.init_error:
        await self.session.log(
            f"mcp: server '{handle.name}' ({handle.url}) init issue:"
            f" {handle.init_error[:200]}"
        )
        if handle.auth_warning:
          auth_notes.append(handle.auth_warning)
        continue
      for tool in handle.tools:
        raw = f"{handle.name}__{tool['name']}"
        qname = _unique_tool_name(raw, taken)
        taken.add(qname)
        self.tools_map[qname] = (handle, tool)
      await self.session.log(
          f"mcp: connected '{handle.name}' ({len(handle.tools)} tools)"
      )

    if not self.tools_map:
      self.mode = "none"
      self._exposed_tools = []
      self._prompt_section = (
          "\n".join(auth_notes) if auth_notes else ""
      )
      return self._prompt_section

    direct_defs = [
        {
            "type": "function",
            "function": {
                "name": qname,
                "description": (t.get("description") or t["name"])[:1024],
                "parameters": (
                    {
                        k: v
                        for k, v in (t.get("inputSchema") or {}).items()
                        if k != "$schema"
                    }
                    or {"type": "object", "properties": {}}
                ),
            },
        }
        for qname, (_, t) in self.tools_map.items()
    ]

    total_schema_bytes = len(
        json.dumps(direct_defs, ensure_ascii=False).encode("utf-8")
    )
    if (
        len(direct_defs) <= self.direct_max_tools
        and total_schema_bytes <= self.direct_max_bytes
    ):
      self.mode = "direct"
      self._exposed_tools = direct_defs
      self._prompt_section = (
          "Live application MCP tools are exposed directly as function tools "
          "(prefixed `<server>__<tool>`). Query them to inspect project state "
          "and perform any required live-app updates."
      )
    else:
      self.mode = "catalog"
      self._exposed_tools = list(MCP_CATALOG_TOOLS)
      by_server: dict[str, list[str]] = {}
      for qname, (srv, _) in self.tools_map.items():
        by_server.setdefault(srv.name, []).append(qname)
      catalog_lines = [
          f"- {srv_name} ({len(names)} tools): {', '.join(names)}"
          for srv_name, names in by_server.items()
      ]
      self._prompt_section = (
          "Live application MCP servers are connected in on-demand catalog "
          "mode to save context tokens. Use `mcp_find(query)` to inspect tool "
          "parameter schemas and `mcp_call(name, arguments)` to invoke them.\n"
          "Available MCP tools:\n"
          + "\n".join(catalog_lines)
      )

    if auth_notes:
      self._prompt_section += "\n\nAuth warnings:\n" + "\n".join(auth_notes)

    await self.session.log(
        f"mcp: mode={self.mode} ({len(self.tools_map)} tools,"
        f" {total_schema_bytes} schema bytes)"
    )
    return self._prompt_section

  def get_tool_definitions(self, read_only: bool = False) -> list[dict[str, Any]]:
    """Returns OpenAI function definitions to expose for MCP."""
    if not self._exposed_tools:
      return []
    if not read_only:
      return list(self._exposed_tools)
    # In read-only mode (Intake/Verifier), expose mcp_find/mcp_call (with
    # read-only prompt guidance) or direct read-only tools.
    if self.mode == "catalog":
      return list(MCP_CATALOG_TOOLS)
    out = []
    for t in self._exposed_tools:
      qname = t["function"]["name"]
      entry = self.tools_map.get(qname)
      if entry is not None and is_tool_read_only(entry[1]):
        out.append(t)
    return out

  def is_mcp_tool(self, name: str) -> bool:
    return name in ("mcp_find", "mcp_call") or name in self.tools_map

  def find_tools(self, query: str) -> str:
    """Searches the MCP tool catalog and returns full JSON schemas."""
    words = [w for w in re.split(r"[^a-z0-9]+", (query or "").lower()) if w]

    def _score(item: tuple[str, tuple[MCPServerHandle, dict[str, Any]]]) -> int:
      qname, (_, t) = item
      qlow = qname.lower()
      haystack = f"{qlow} {(t.get('description') or '').lower()}"
      return (
          (query.strip().lower() == qlow) * 100
          + sum(w in qlow for w in words) * 3
          + sum(w in haystack for w in words)
      )

    ranked = sorted(self.tools_map.items(), key=_score, reverse=True)
    best = [item for item in ranked[:8] if _score(item) > 0]
    if not best:
      sample = ", ".join(list(self.tools_map.keys())[:25])
      return (
          f"no MCP tool matched {query!r}. Sample available tools: {sample}"
      )

    entries = [
        f"{qname}: {(t.get('description') or '')[:400]}\n"
        f"parameters: {json.dumps(t.get('inputSchema') or {}, ensure_ascii=False)}"
        for qname, (_, t) in best
    ]
    while len(entries) > 1 and len("\n\n".join(entries)) > MCP_TOOL_RESULT_MAX_CHARS:
      entries.pop()
    return "\n\n".join(entries)

  async def execute_mcp_tool(
      self, name: str, args: dict[str, Any], *, read_only: bool = False
  ) -> tuple[str, list[dict[str, str]], bool]:
    """Executes `mcp_find`, `mcp_call`, or a direct MCP tool."""
    if name == "mcp_find":
      return self.find_tools(str(args.get("query") or "")), [], False

    if name == "mcp_call":
      target = str(args.get("name") or "").strip()
      call_args = args.get("arguments")
      if call_args is None:
        call_args = {}
      if not isinstance(call_args, dict):
        return "error: mcp_call `arguments` must be a JSON object", [], True
      return await self.call_by_name(target, call_args, read_only=read_only)

    return await self.call_by_name(name, args, read_only=read_only)

  async def call_by_name(
      self, name: str, arguments: dict[str, Any], *, read_only: bool = False
  ) -> tuple[str, list[dict[str, str]], bool]:
    """Calls a qualified (or unambiguous raw) MCP tool by name."""
    entry = self.tools_map.get(name)
    if entry is None:
      # Try matching raw tool name if unambiguous
      matches = [
          (q, val)
          for q, val in self.tools_map.items()
          if val[1]["name"] == name or q.endswith(f"__{name}")
      ]
      if len(matches) == 1:
        name, entry = matches[0]
      elif len(matches) > 1:
        names = ", ".join(m[0] for m in matches[:5])
        return (
            f"error: ambiguous MCP tool {name!r}; specify one of: {names}",
            [],
            True,
        )
      else:
        return (
            f"error: unknown MCP tool {name!r}; use mcp_find to locate valid"
            " names",
            [],
            True,
        )

    handle, tool_def = entry
    if read_only and not is_tool_read_only(tool_def):
      return (
          f"error: MCP tool {name} appears mutating and is blocked in read-only"
          " verification/intake mode",
          [],
          True,
      )
    text, images, is_err = await handle.call_tool(tool_def["name"], arguments)
    if is_err and f"[Tool inputSchema for {name}]" not in text:
      schema = tool_def.get("inputSchema")
      if isinstance(schema, dict):
        compact = json.dumps(
            {k: v for k, v in schema.items() if k != "$schema"},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if len(compact) > SCHEMA_ECHO_MAX_CHARS:
          compact = compact[: SCHEMA_ECHO_MAX_CHARS - 3] + "..."
        suffix = f"\n[Tool inputSchema for {name}]: {compact}"
        max_head = max(0, MCP_TOOL_RESULT_MAX_CHARS - len(suffix))
        text = f"{_clip(text, max_head)}{suffix}"
    return text, images, is_err

  @staticmethod
  def _is_safe_discovery_tool(tool_def: dict[str, Any]) -> bool:
    """True iff tool has a strictly read-only discovery name & no required args."""
    tname = str(tool_def.get("name") or "")
    tokens = set(_tokenize_tool_name(tname))
    if tokens & (MUTATING_VERBS | DISCOVERY_SKIP_TOKENS):
      return False
    if not READONLY_DISCOVERY_RE.search(tname):
      return False
    schema = tool_def.get("inputSchema") or {}
    required = schema.get("required") or []
    return not required

  async def run_world_discovery(
      self, *, enabled: bool = True, is_trivial: bool = False
  ) -> str:
    """Automatic Phase-0 World Discovery across live MCP apps.

    Safely probes read-only, zero-required-arg listing tools (e.g., OpenProject
    projects/work packages, Wiki pages, Email inbox, Nextcloud files) with
    graceful 401/auth recovery so a single auth error NEVER aborts the task.
    """
    if not enabled or is_trivial or not self.servers:
      return ""

    candidates: list[tuple[str, MCPServerHandle, dict[str, Any]]] = []
    for qname, (handle, tool_def) in self.tools_map.items():
      if self._is_safe_discovery_tool(tool_def):
        candidates.append((qname, handle, tool_def))

    # Include any server-level auth/init warnings even if no tools loaded
    warnings: list[str] = [
        srv.auth_warning or f"Server '{srv.name}' unavailable: {srv.init_error}"
        for srv in self.servers
        if srv.init_error
    ]

    if not candidates and not warnings:
      return ""

    probes = candidates[:MAX_DISCOVERY_PROBES]
    sem = asyncio.Semaphore(4)
    findings: list[str] = []

    async def _probe(
        qname: str, handle: MCPServerHandle, tool_def: dict[str, Any]
    ) -> tuple[str, str, bool]:
      async with sem:
        text, _imgs, is_err = await handle.call_tool(tool_def["name"], {})
        return qname, text, is_err

    if probes:
      results = await asyncio.gather(
          *(_probe(q, h, t) for q, h, t in probes),
          return_exceptions=False,
      )
      for qname, text, is_err in results:
        snippet = _clip(text.strip(), DISCOVERY_SNIPPET_CHARS)
        if is_err:
          warnings.append(f"{qname} -> {snippet}")
        else:
          findings.append(f"### {qname}\n{snippet}")

    sections: list[str] = []
    if findings:
      sections.append("## Phase-0 Live World Discovery\n" + "\n\n".join(findings))
    if warnings:
      sections.append(
          "## Phase-0 MCP Access / Auth Warnings (Non-Fatal — Continue Task)\n"
          + "\n".join(f"- {w}" for w in warnings)
      )

    report = _clip("\n\n".join(sections), DISCOVERY_TOTAL_CHARS)
    self.world_discovery_report = report
    if report:
      await self.session.log(
          f"mcp: phase-0 discovery probed {len(probes)} tools,"
          f" {len(findings)} ok, {len(warnings)} warnings"
      )
    return report
