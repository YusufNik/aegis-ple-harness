"""Hybrid Streamable-HTTP MCP client with Phase-0 World Discovery & auth recovery."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import random
import re
from typing import Any

from aegis.tools.workspace import encode_image_for_vlm
import taskbridge

MCP_TOOL_RESULT_MAX_CHARS = 30_000
SCHEMA_ECHO_MAX_CHARS = 2_000
MAX_DISCOVERY_PROBES = 8
DISCOVERY_PROBE_TIMEOUT_SEC = 15.0
DISCOVERY_TOTAL_TIMEOUT_SEC = 60.0
DISCOVERY_SNIPPET_CHARS = 1_200
DISCOVERY_TOTAL_CHARS = 8_000
MCP_HANDSHAKE_TIMEOUT_SEC = 25.0
MCP_FIND_MAX_SIGNATURES = 16
MCP_FIND_MAX_FULL_SCHEMAS = 8

AUTH_ERROR_RE = re.compile(
    r"\b(401|403|unauthenticated|unauthorized|invalid.?token|auth(?:entication)?"
    r"\s+(?:failed|required|error)|forbidden)\b",
    re.I,
)
TRANSIENT_START_RE = re.compile(
    r"\b(500|502|503|504|temporarily unavailable|connection reset"
    r"|connection refused|cannot connect|connect call failed|econnrefused"
    r"|timed out|broken pipe|not ready|starting)\b",
    re.I,
)
# Explicit MCP session-ID expiry messages (NEVER generic app "404" in JSON-RPC!)
SESSION_EXPIRED_TEXT_RE = re.compile(
    r"no\s+valid\s+session\s+id"
    r"|session\s+(?:not\s+found|expired|invalid|terminated)"
    r"|mcp-session-id"
    r"|server\s+not\s+initialized",
    re.I,
)
# Unanchored service-prefix-tolerant read-only discovery tool names
# Matches both `list_projects` and `openproject_list_projects` / `mail_list_emails`!
READONLY_DISCOVERY_RE = re.compile(
    r"(?:^|_)(?:list|get|fetch|show|whoami|current_user|status)"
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
    "unassign",
    "close",
    "reopen",
    "approve",
    "reject",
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
    "reply",
    "forward",
    "append",
    "insert",
    "replace",
    "save",
    "complete",
    "cancel",
    "clear",
    "transition",
    "mark",
    "publish",
    "comment",
    "invite",
    "accept",
    "decline",
    "share",
    "revoke",
    "lock",
    "unlock",
    "reset",
    "sync",
    "trigger",
    "import",
    "restore",
    "resolve",
    "flag",
    "unflag",
    "star",
    "pin",
    "label",
    "tag",
    "subscribe",
    "unsubscribe",
    "dismiss",
    "acknowledge",
    "escalate",
    "schedule",
    "reschedule",
    "book",
    "enroll",
    "register",
    "unregister",
    "enable",
    "disable",
    "start",
    "stop",
    "restart",
    "kill",
    "flush",
    "drop",
    "truncate",
    "format",
    "apply",
    "install",
    "uninstall",
    "deploy",
    "rollback",
    "checkout",
    "commit",
    "push",
})
READONLY_VERBS = frozenset({
    "get",
    "list",
    "read",
    "search",
    "find",
    "fetch",
    "show",
    "query",
    "inspect",
    "describe",
    "whoami",
    "status",
    "check",
    "view",
    "count",
    "head",
    "stat",
    "exists",
    "lookup",
    "browse",
    "dir",
    "ls",
    "cat",
    "info",
    "summary",
    "health",
    "ping",
    "version",
    "me",
    "current",
    "history",
    "diff",
    "preview",
    "export",
    "download",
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
  """Strict read-only policy for `read_only=True` phases (Intake & Verifier).

  1. Honors `annotations.readOnlyHint` verbatim when explicitly boolean.
  2. Otherwise enforces a strict allowlist: ZERO tokens in `MUTATING_VERBS` AND
     at least one token in `READONLY_VERBS`. Unknown/ambiguous tool names are
     default-denied in read-only mode.
  """
  annotations = tool_def.get("annotations")
  if isinstance(annotations, dict) and isinstance(
      annotations.get("readOnlyHint"), bool
  ):
    return annotations["readOnlyHint"]
  raw_name = str(tool_def.get("name") or "")
  tokens = set(_tokenize_tool_name(raw_name))
  if tokens & MUTATING_VERBS:
    return False
  return bool(tokens & READONLY_VERBS)


def _format_compact_schema(
    schema: dict[str, Any], max_chars: int = SCHEMA_ECHO_MAX_CHARS
) -> str:
  """Formats a JSON schema placing `required` fields FIRST so truncation never hides them."""
  if not isinstance(schema, dict):
    return "{}"
  ordered: dict[str, Any] = {}
  if "type" in schema:
    ordered["type"] = schema["type"]
  if "required" in schema:
    ordered["required"] = schema["required"]
  props = schema.get("properties")
  if isinstance(props, dict):
    req_set = set(schema.get("required") or [])
    ordered_props: dict[str, Any] = {}
    for k in sorted(props.keys(), key=lambda x: (0 if x in req_set else 1, x)):
      ordered_props[k] = props[k]
    ordered["properties"] = ordered_props
  for k, v in schema.items():
    if k not in ("$schema", "type", "required", "properties"):
      ordered[k] = v
  compact = json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))
  if len(compact) > max_chars:
    return compact[: max(0, max_chars - 3)] + "..."
  return compact


def _tool_signature(qname: str, tool_def: dict[str, Any]) -> str:
  """Builds a concise 1-line signature showing required & optional params."""
  schema = tool_def.get("inputSchema") or {}
  props = schema.get("properties") if isinstance(schema, dict) else None
  req = list(schema.get("required") or []) if isinstance(schema, dict) else []
  req_set = set(req)
  params: list[str] = []
  if isinstance(props, dict):
    for k in req:
      if k in props:
        params.append(f"{k}*")
    for k in props:
      if k not in req_set:
        params.append(k)
  desc = (tool_def.get("description") or "").strip().splitlines()[0][:120]
  param_str = ", ".join(params[:10]) + ("..." if len(params) > 10 else "")
  return f"{qname}({param_str}) — {desc}" if desc else f"{qname}({param_str})"


MCP_CATALOG_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "mcp_find",
            "description": (
                "Search the task's MCP tool catalog by name, keywords, or"
                " parameter names and return signatures + JSON schemas"
                " balanced across all connected servers."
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


def _format_mcp_result(
    result: dict[str, Any],
) -> tuple[str, list[dict[str, str]], bool]:
  """Formats an MCP `tools/call` result into `(text, images, is_error)`.

  Preserves `structuredContent` alongside text content so terse `"ok"` text
  never hides structured JSON fields!
  """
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
  if structured is not None:
    s_json = json.dumps(structured, ensure_ascii=False)
    existing = "\n".join(p for p in parts if p).strip()
    if not existing:
      parts.append(s_json)
    elif s_json not in existing:
      parts.append(f"[structuredContent]\n{s_json}")
  elif not parts and result:
    parts.append(json.dumps(result, ensure_ascii=False))

  text = "\n".join(p for p in parts if p) or "(empty MCP result)"
  return _clip(text, MCP_TOOL_RESULT_MAX_CHARS), images, is_error


def _is_confirmed_session_expiry(
    exc: BaseException, *, had_session_id: bool
) -> bool:
  """True ONLY for genuine MCP Streamable-HTTP session expiry (never app 404)."""
  err = str(exc)
  if SESSION_EXPIRED_TEXT_RE.search(err):
    return True
  if isinstance(exc, taskbridge.MCPError) and exc.is_http_error:
    if exc.status_code in (404, 410) and had_session_id:
      return True
  return False


@dataclasses.dataclass
class MCPServerHandle:
  """Connection wrapper around one task MCP server over WS `http`."""

  session: Any
  name: str
  url: str
  timeout_sec: int = 180
  startup_retry_waits: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0)
  client: taskbridge.MCPClient | None = None
  tools: list[dict[str, Any]] = dataclasses.field(default_factory=list)
  init_error: str | None = None
  auth_warning: str | None = None
  _reinit_lock: asyncio.Lock = dataclasses.field(
      default_factory=asyncio.Lock, repr=False
  )

  async def start(self) -> None:
    """Initializes Streamable HTTP session with boot retries on transient errors."""
    last_err: str | None = None
    max_attempts = 1 + len(self.startup_retry_waits)
    for attempt in range(max_attempts):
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
        if AUTH_ERROR_RE.search(err):
          break
        if attempt < len(self.startup_retry_waits) and (
            isinstance(exc, asyncio.TimeoutError)
            or TRANSIENT_START_RE.search(err)
        ):
          base_wait = self.startup_retry_waits[attempt]
          jitter = base_wait * random.uniform(0.8, 1.2)
          await asyncio.sleep(jitter)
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
      self,
      tool_name: str,
      arguments: dict[str, Any],
      *,
      allow_session_replay: bool = False,
  ) -> tuple[str, list[dict[str, str]], bool]:
    """Invokes `tool_name` with safe session-expiry recovery & 401 guidance.

    Only replays a call after session re-initialization when
    `allow_session_replay=True` (verified read-only tools); mutating calls are
    NEVER auto-replayed to prevent duplicate side effects.
    """
    if self.client is None:
      await self.start()
      if self.client is None or self.init_error:
        return (
            f"MCP error: server '{self.name}' unavailable ({self.init_error})",
            [],
            True,
        )

    for attempt in range(2):
      had_session_id = bool(self.client.headers.get("Mcp-Session-Id"))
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
        if attempt == 0 and _is_confirmed_session_expiry(
            exc, had_session_id=had_session_id
        ):
          async with self._reinit_lock:
            self.client.headers.pop("Mcp-Session-Id", None)
            try:
              await self.client.initialize()
            except Exception:  # pylint: disable=broad-exception-caught
              pass
          if allow_session_replay:
            continue
          return (
              f"MCP session expired during non-read-only call"
              f" {self.name}/{tool_name} ({err[:240]}). Session has been"
              " re-initialized, but this write was NOT auto-replayed to"
              " prevent duplicate mutations — read back live state before"
              " retrying if needed.",
              [],
              True,
          )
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


def _stem_token(word: str) -> str:
  if len(word) > 4 and word.endswith("ies"):
    return word[:-3] + "y"
  if len(word) > 3 and word.endswith("es") and not word.endswith(("ses", "xes")):
    return word[:-1]
  if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
    return word[:-1]
  return word


class MCPManager:
  """Hybrid MCP tool registry + automatic Phase-0 World Discovery."""

  def __init__(
      self,
      session: Any,
      *,
      direct_max_tools: int = 64,
      direct_max_bytes: int = 25_000,
      reserved_names: set[str] | None = None,
      startup_retry_waits: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0),
  ):
    self.session = session
    self.direct_max_tools = direct_max_tools
    self.direct_max_bytes = direct_max_bytes
    self.reserved_names: set[str] = set(reserved_names or ())
    self._startup_retry_waits = startup_retry_waits

    self.servers: list[MCPServerHandle] = []
    # qualified_name -> (MCPServerHandle, tool_dict)
    self.tools_map: dict[str, tuple[MCPServerHandle, dict[str, Any]]] = {}
    self.mode: str = "none"  # "none" | "direct" | "catalog"
    self._exposed_tools: list[dict[str, Any]] = []
    self._prompt_section: str = ""
    self.world_discovery_report: str = ""

  async def _rebuild_registry(self) -> str:
    """Rebuilds `tools_map`, direct/catalog mode, and prompt summary."""
    taken = set(self.reserved_names)
    self.tools_map = {}
    auth_notes: list[str] = []

    for handle in self.servers:
      if handle.init_error:
        if handle.auth_warning:
          auth_notes.append(handle.auth_warning)
        continue
      for tool in handle.tools:
        raw = f"{handle.name}__{tool['name']}"
        qname = _unique_tool_name(raw, taken)
        taken.add(qname)
        self.tools_map[qname] = (handle, tool)

    if not self.tools_map:
      self.mode = "none"
      self._exposed_tools = []
      self._prompt_section = "\n".join(auth_notes) if auth_notes else ""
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

  async def connect_all(self) -> str:
    """Connects all task MCP servers and selects direct vs catalog mode."""
    specs = list(getattr(self.session, "mcp_servers", None) or [])
    if not specs:
      self.mode = "none"
      self._exposed_tools = []
      self._prompt_section = ""
      return ""

    handles: list[MCPServerHandle] = []
    for idx, spec in enumerate(specs):
      if not isinstance(spec, dict) or not spec.get("url"):
        continue
      name = str(spec.get("name") or f"mcp{idx + 1}")
      handles.append(
          MCPServerHandle(
              session=self.session,
              name=name,
              url=str(spec["url"]),
              startup_retry_waits=self._startup_retry_waits,
          )
      )

    if handles:
      await asyncio.gather(*(h.start() for h in handles))

    self.servers = handles
    for handle in handles:
      if handle.init_error:
        await self.session.log(
            f"mcp: server '{handle.name}' ({handle.url}) init issue:"
            f" {handle.init_error[:200]}"
        )
      else:
        await self.session.log(
            f"mcp: connected '{handle.name}' ({len(handle.tools)} tools)"
        )
    return await self._rebuild_registry()

  async def reconnect_failed(self) -> int:
    """Retries any non-auth failed MCP servers (e.g. slow-booting world apps)."""
    failed = [
        h
        for h in self.servers
        if h.init_error and not AUTH_ERROR_RE.search(h.init_error)
    ]
    if not failed:
      return 0
    await asyncio.gather(*(h.start() for h in failed))
    recovered = sum(1 for h in failed if not h.init_error)
    if recovered:
      await self._rebuild_registry()
    return recovered

  def get_tool_definitions(self, read_only: bool = False) -> list[dict[str, Any]]:
    """Returns OpenAI function definitions to expose for MCP."""
    if not self._exposed_tools:
      return []
    if not read_only:
      return list(self._exposed_tools)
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
    """Searches the MCP catalog across names, descriptions & params balanced across servers."""
    words = [w for w in re.split(r"[^a-z0-9]+", (query or "").lower()) if w]
    stems = {_stem_token(w) for w in words}
    q_stripped = (query or "").strip().lower()

    def _score(
        item: tuple[str, tuple[MCPServerHandle, dict[str, Any]]],
    ) -> int:
      qname, (_, t) = item
      qlow = qname.lower()
      desc_low = (t.get("description") or "").lower()
      props = (t.get("inputSchema") or {}).get("properties") or {}
      param_low = (
          " ".join(str(k).lower() for k in props.keys())
          if isinstance(props, dict)
          else ""
      )
      haystack = f"{qlow} {desc_low} {param_low}"
      hay_stems = {
          _stem_token(tok)
          for tok in re.split(r"[^a-z0-9]+", haystack)
          if tok
      }
      score = (
          (q_stripped == qlow) * 100
          + sum(w in qlow for w in words) * 4
          + sum(w in param_low for w in words) * 2
          + sum(w in haystack for w in words)
          + sum(s in hay_stems for s in stems) * 2
      )
      return score

    scored = [(item, _score(item)) for item in self.tools_map.items()]
    matched = [(it, sc) for it, sc in scored if sc > 0]
    if not matched:
      sample = ", ".join(list(self.tools_map.keys())[:25])
      return f"no MCP tool matched {query!r}. Sample available tools: {sample}"

    # Group by server and select round-robin so one noisy server never crowds out others
    by_srv: dict[str, list[tuple[tuple[str, tuple[MCPServerHandle, dict[str, Any]]], int]]] = {}
    for item, sc in sorted(matched, key=lambda x: (-x[1], x[0][0])):
      srv_name = item[1][0].name
      by_srv.setdefault(srv_name, []).append((item, sc))

    # Order servers by their top match score
    srv_order = sorted(
        by_srv.keys(), key=lambda s: (-by_srv[s][0][1], s)
    )
    selected: list[tuple[str, tuple[MCPServerHandle, dict[str, Any]]]] = []
    idx = 0
    while len(selected) < MCP_FIND_MAX_SIGNATURES:
      progressed = False
      for s in srv_order:
        bucket = by_srv[s]
        if idx < len(bucket):
          selected.append(bucket[idx][0])
          progressed = True
          if len(selected) >= MCP_FIND_MAX_SIGNATURES:
            break
      if not progressed:
        break
      idx += 1

    extra_count = max(0, len(matched) - len(selected))
    sig_lines = [
        f"- {_tool_signature(qname, t)}" for qname, (_, t) in selected
    ]
    header = (
        f"Matched {len(matched)} MCP tool(s) across {len(by_srv)} server(s)"
        + (f" (+{extra_count} more matching tools)" if extra_count else "")
        + ":\n"
        + "\n".join(sig_lines)
    )

    detail_entries = [
        f"### {qname}\n{(t.get('description') or '')[:300]}\n"
        f"parameters: {_format_compact_schema(t.get('inputSchema') or {}, max_chars=2400)}"
        for qname, (_, t) in selected[:MCP_FIND_MAX_FULL_SCHEMAS]
    ]
    out_parts = [header, "\n\n".join(detail_entries)]
    while (
        len(detail_entries) > 1
        and len("\n\n".join(out_parts)) > MCP_TOOL_RESULT_MAX_CHARS
    ):
      detail_entries.pop()
      out_parts = [header, "\n\n".join(detail_entries)]
    return "\n\n".join(out_parts)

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
    tool_is_ro = is_tool_read_only(tool_def)
    if read_only and not tool_is_ro:
      return (
          f"error: MCP tool {name} is not allowlisted as read-only and is"
          " blocked in read-only verification/intake mode",
          [],
          True,
      )
    text, images, is_err = await handle.call_tool(
        tool_def["name"], arguments, allow_session_replay=tool_is_ro
    )
    if is_err and f"[Tool inputSchema for {name}]" not in text:
      schema = tool_def.get("inputSchema")
      if isinstance(schema, dict):
        compact = _format_compact_schema(schema, max_chars=SCHEMA_ECHO_MAX_CHARS)
        suffix = f"\n[Tool inputSchema for {name}]: {compact}"
        max_head = max(0, MCP_TOOL_RESULT_MAX_CHARS - len(suffix))
        text = f"{_clip(text, max_head)}{suffix}"
    return text, images, is_err

  @staticmethod
  def _is_safe_discovery_tool(tool_def: dict[str, Any]) -> bool:
    """True iff tool is strictly read-only, matches discovery pattern & needs 0 args."""
    if not is_tool_read_only(tool_def):
      return False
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
    """Automatic Phase-0 World Discovery balanced round-robin across all servers."""
    if not enabled or is_trivial or not self.servers:
      return ""

    by_server: dict[str, list[tuple[str, MCPServerHandle, dict[str, Any]]]] = {}
    for qname, (handle, tool_def) in self.tools_map.items():
      if self._is_safe_discovery_tool(tool_def):
        by_server.setdefault(handle.name, []).append((qname, handle, tool_def))

    warnings: list[str] = [
        srv.auth_warning or f"Server '{srv.name}' unavailable: {srv.init_error}"
        for srv in self.servers
        if srv.init_error
    ]

    if not by_server and not warnings:
      return ""

    # Select up to MAX_DISCOVERY_PROBES round-robin across all servers
    probes: list[tuple[str, MCPServerHandle, dict[str, Any]]] = []
    srv_names = list(by_server.keys())
    idx = 0
    while len(probes) < MAX_DISCOVERY_PROBES and srv_names:
      progressed = False
      for sname in srv_names:
        bucket = by_server[sname]
        if idx < len(bucket):
          probes.append(bucket[idx])
          progressed = True
          if len(probes) >= MAX_DISCOVERY_PROBES:
            break
      if not progressed:
        break
      idx += 1

    sem = asyncio.Semaphore(4)
    findings: list[str] = []

    async def _probe(
        qname: str, handle: MCPServerHandle, tool_def: dict[str, Any]
    ) -> tuple[str, str, bool]:
      async with sem:
        try:
          text, _imgs, is_err = await asyncio.wait_for(
              handle.call_tool(
                  tool_def["name"], {}, allow_session_replay=True
              ),
              timeout=DISCOVERY_PROBE_TIMEOUT_SEC,
          )
          return qname, text, is_err
        except asyncio.TimeoutError:
          return (
              qname,
              f"discovery probe timed out after {DISCOVERY_PROBE_TIMEOUT_SEC}s",
              True,
          )

    if probes:
      try:
        results = await asyncio.wait_for(
            asyncio.gather(
                *(_probe(q, h, t) for q, h, t in probes),
                return_exceptions=False,
            ),
            timeout=DISCOVERY_TOTAL_TIMEOUT_SEC,
        )
      except asyncio.TimeoutError:
        results = []
        warnings.append(
            f"Phase-0 discovery timed out after {DISCOVERY_TOTAL_TIMEOUT_SEC}s"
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
