"""Streaming SSE LLM client via httpx with full Gemini & Claude quirk handling."""

from __future__ import annotations

import asyncio
import copy
import email.utils
import json
import math
import random
import re
import time
from typing import Any, Awaitable, Callable

import httpx

from aegis.config import HarnessConfig, ModelSpec, TokenTelemetry, step_down_effort
import taskbridge

RETRY_WAITS = (5, 15, 30, 60, 120)
MAX_RETRY_TOTAL_SEC = 1140.0  # ~19 min outage-proof retry ceiling
MAX_STREAM_STALL_RETRIES = 2  # cap consecutive stalled-stream retries per turn
MAX_SINGLE_CALL_SEC = 1200.0  # 20 min hard cap on a single LLM call
STREAM_IDLE_STALL_SEC = 300.0  # 5 min semantic-delta stall watchdog
MAX_TOOL_ARGS_BYTES = 10 * 1024 * 1024
MIN_OUTPUT_TOKENS = 1024
CONTEXT_MARGIN = 1024

DELTA_STANDARD_FIELDS = frozenset(
    {"role", "content", "tool_calls", "reasoning", "reasoning_content", "refusal"}
)
CALL_STANDARD_FIELDS = frozenset({"index", "id", "type", "function"})
FUNCTION_STANDARD_FIELDS = frozenset({"name", "arguments"})

# Forbidden top-level parameter names
GEMINI_FORBIDDEN_PARAMS = frozenset({"thinkingBudget", "thinking_budget"})
CLAUDE_FORBIDDEN_PARAMS = frozenset(
    {"temperature", "top_p", "top_k", "budget_tokens"}
)

BILLING_EXHAUSTED_RE = re.compile(
    r"no\s+credits?\s+remaining"
    r"|insufficient[_\s-]?quota"
    r"|credit\s+balance\s+is\s+too\s+low"
    r"|billing[^.\n]{0,60}(?:hard\s+limit|exceeded|exhausted|disabled|inactive)"
    r"|out\s+of\s+credits?",
    re.I,
)
TRANSIENT_QUOTA_RE = re.compile(
    r"\b(429|500|502|503|504|resource_exhausted|rate[_\s-]?limit(?:ed)?"
    r"|quota\s+exceeded|tokens?\s+per\s+minute|requests?\s+per\s+minute"
    r"|overloaded|temporarily\s+unavailable|too\s+many\s+requests)\b",
    re.I,
)
TRANSIENT_ERROR_TYPES = frozenset({
    "rate_limit_error",
    "overloaded_error",
    "server_error",
    "api_error",
    "resource_exhausted",
    "service_unavailable",
})
CONTEXT_FULL_RE = re.compile(
    r"context.?(length|window|size|limit)|maximum context|too many tokens"
    r"|prompt is too long|maximum prompt length"
    r"|(input|prompt|request|messages?)\b[^.]{0,40}(too long|exceed)"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
WINDOW_RE = re.compile(
    r"maximum context length (?:is |of )?(\d+)"
    r"|context (?:window|length|size)(?: limit)?(?: is| of)? (\d+)"
    r"|tokens? > (\d+) maximum|maximum number of tokens allowed \((\d+)\)"
    r"|maximum prompt length is (\d+)",
    re.I,
)
PROMPT_RE = re.compile(
    r"(\d+) input tokens|(\d+) in the messages|prompt is too long: (\d+)"
    r"|input token count \((\d+)\)|request contains (\d+) tokens",
    re.I,
)
UNSUPPORTED_RE = re.compile(
    r"unsupported|unknown|unrecognized|not (?:supported|allowed|permitted)"
    r"|extra inputs are not permitted|unexpected keyword",
    re.I,
)
RESPONSES_ONLY_RE = re.compile(
    r"/v1/responses|not supported.{0,80} in /v1/chat/completions"
    r"|function tools conflict with.{0,80}reasoning_effort",
    re.I,
)
THINKING_SIGNATURE_RE = re.compile(
    r"(?:invalid\s+`?signature`?.{0,100}`?thinking`?"
    r"|`?thinking`?.{0,100}`?signature`?"
    r"|bound to a different conversation"
    r"|content before this block differs)",
    re.I | re.S,
)
BAD_REQUEST_TYPES = frozenset({
    "invalid_request_error",
    "context_length_exceeded",
    "invalid_value",
    "invalid_prompt",
})


class LLMError(RuntimeError):
  """Base error for LLM client failures."""


class HTTPStatusError(LLMError):
  """HTTP error returned by the model endpoint."""

  def __init__(
      self,
      status_code: int,
      message: str,
      *,
      retry_after: float | None = None,
  ):
    super().__init__(f"HTTP {status_code}: {message}")
    self.status_code = status_code
    self.body = message
    self.retry_after = retry_after


def _parse_retry_after(raw: str | None) -> float | None:
  """Parses HTTP `Retry-After` header (seconds or HTTP-date) into float seconds."""
  if not raw or not raw.strip():
    return None
  s = raw.strip()
  try:
    val = float(s)
    if math.isfinite(val) and val >= 0:
      return min(val, 180.0)
  except ValueError:
    pass
  try:
    dt = email.utils.parsedate_to_datetime(s)
    delta = dt.timestamp() - time.time()
    if math.isfinite(delta) and delta > 0:
      return min(delta, 180.0)
  except (TypeError, ValueError, OverflowError):
    pass
  return None


class OutOfTime(LLMError):
  """Raised when retrying a failed call would exceed the session deadline."""


class CutOff(asyncio.TimeoutError):
  """Raised when a streamed reply hits the per-call deadline."""

  def __init__(self, reply: Reply | None = None):
    super().__init__()
    self.reply = reply


class StreamCut(LLMError):
  """Raised when an SSE stream ends without a finish reason or drops mid-turn."""

  def __init__(
      self,
      message: str,
      reply: Reply | None = None,
      *,
      stalled: bool = False,
  ):
    super().__init__(message)
    self.reply = reply
    self.stalled = stalled


def _apply_aborted_wire_usage(reply: Reply, payload_bytes: int) -> None:
  """Estimates billed wire tokens when a stream aborts before a `usage` chunk."""
  if reply.input_tokens or reply.output_tokens or reply.cache_read_tokens:
    return
  reply.input_tokens = max(1, payload_bytes // 4)
  reply.output_tokens = max(0, reply._wire_bytes_received // 4)
  reply.cache_read_tokens = 0
  reply._usage_estimated = True


class StreamBadRequest(LLMError):
  """Raised when an SSE stream reports a non-retryable 400-equivalent error."""


def visible_text(text: str) -> str:
  """Strips inline `<think>...</think>` blocks from assistant text."""
  return re.sub(r"<think>.*?(</think>|$)", "", text or "", flags=re.S).strip()


def merge_thinking_blocks(
    blocks: list[dict[str, Any]], new: list[Any]
) -> list[dict[str, Any]]:
  """Accumulates streamed Claude `thinking_blocks` deltas.

  Joins consecutive deltas into the current block until a `signature` closes it;
  redacted blocks (containing `data`) arrive whole and stay separate.
  """
  out = [dict(b) for b in blocks]
  for b in new:
    if not isinstance(b, dict):
      continue
    last = out[-1] if out else None
    if (
        last is None
        or last.get("signature")
        or last.get("data")
        or b.get("data")
        or last.get("type") != b.get("type")
    ):
      out.append(dict(b))
      continue
    last["thinking"] = (last.get("thinking") or "") + (b.get("thinking") or "")
    if b.get("signature"):
      last["signature"] = b["signature"]
  return out


def merge_extra(old: Any, new: Any, key: str = "") -> Any:
  """Recursively merges provider-specific extra fields from stream deltas.

  Never overwrites a non-empty string (such as Gemini `thought_signature`)
  with a trailing empty `""` delta.
  """
  if key == "thinking_blocks" and isinstance(new, list):
    return merge_thinking_blocks(old if isinstance(old, list) else [], new)
  if isinstance(old, str) and old and isinstance(new, str) and not new:
    return old
  if isinstance(old, dict) and isinstance(new, dict):
    merged_dict = dict(old)
    for k, v in new.items():
      if v is not None:
        merged_dict[k] = merge_extra(merged_dict.get(k), v, k)
    return merged_dict
  if isinstance(old, list) and isinstance(new, list):
    return old + new
  return new


def is_signed_thinking(block: Any) -> bool:
  """Returns True if a Claude thinking block is signed or redacted."""
  return isinstance(block, dict) and bool(
      block.get("signature") or block.get("data")
  )


def drop_thinking(
    message: dict[str, Any],
    unless: Callable[[Any], bool] = lambda _block: False,
) -> dict[str, Any]:
  """Filters `thinking_blocks` in `message`, keeping blocks matching `unless`."""
  if isinstance(message.get("thinking_blocks"), list):
    kept = [b for b in message["thinking_blocks"] if unless(b)]
    if kept:
      message["thinking_blocks"] = kept
    else:
      message.pop("thinking_blocks", None)
  fields = message.get("provider_specific_fields")
  if isinstance(fields, dict) and isinstance(fields.get("thinking_blocks"), list):
    kept = [b for b in fields["thinking_blocks"] if unless(b)]
    new_fields = dict(fields)
    if kept:
      new_fields["thinking_blocks"] = kept
    else:
      new_fields.pop("thinking_blocks", None)
    if new_fields:
      message["provider_specific_fields"] = new_fields
    else:
      message.pop("provider_specific_fields", None)
  return message


def strip_all_thinking_blocks(messages: list[dict[str, Any]]) -> int:
  """Removes `thinking_blocks` from every message in `messages`; returns count stripped."""
  stripped = 0
  for m in messages:
    had_top = bool(m.get("thinking_blocks"))
    psf = m.get("provider_specific_fields")
    had_psf = isinstance(psf, dict) and bool(psf.get("thinking_blocks"))
    if had_top or had_psf:
      drop_thinking(m)
      stripped += 1
  return stripped


def parse_tool_arguments(call: dict[str, Any]) -> dict[str, Any] | str:
  """Parses a tool call's JSON arguments or returns an error string.

  Rewrites `call["arguments"]` as canonical JSON (`"{}"` on error) with
  `allow_nan=False` (rejecting `1e400 -> Infinity`), depth/size protection,
  and dict-valued argument support.
  """
  def _reject_const(const: str) -> None:
    raise ValueError(f"{const} is not valid JSON")

  raw_args = call.get("arguments")
  try:
    if isinstance(raw_args, dict):
      args = raw_args
    elif raw_args is None or raw_args == "":
      args = {}
    elif isinstance(raw_args, str):
      if len(raw_args.encode("utf-8", "replace")) > MAX_TOOL_ARGS_BYTES:
        raise ValueError("tool arguments exceed maximum allowed size")
      args = json.loads(raw_args, parse_constant=_reject_const)
    else:
      raise ValueError("arguments must be a JSON object or string")
    if not isinstance(args, dict):
      raise ValueError("arguments must be a JSON object")
    call["arguments"] = (
        json.dumps(args, ensure_ascii=False, allow_nan=False)
        .encode("utf-8", "replace")
        .decode("utf-8")
    )
    return args
  except (ValueError, TypeError, RecursionError) as exc:
    call["arguments"] = "{}"
    return (
        f"error: tool call arguments are not a valid JSON object ({exc}); "
        "send the call again with valid JSON"
    )


def coerce_strict_tool_args(
    args: dict[str, Any], schema: dict[str, Any]
) -> dict[str, Any] | str:
  """Validates/coerces boolean schema properties strictly (never `"false"` -> `True`)."""
  props = schema.get("properties") if isinstance(schema, dict) else None
  if not isinstance(props, dict) or not args:
    return args
  out = dict(args)
  for k, val in list(out.items()):
    pspec = props.get(k)
    if not isinstance(pspec, dict):
      continue
    ptype = pspec.get("type")
    is_bool_prop = ptype == "boolean" or (
        isinstance(ptype, list) and "boolean" in ptype
    )
    if not is_bool_prop or val is None or isinstance(val, bool):
      continue
    if isinstance(val, str):
      low = val.strip().lower()
      if low in ("true", "1", "yes"):
        out[k] = True
      elif low in ("false", "0", "no"):
        out[k] = False
      else:
        return (
            f"error: parameter {k!r} expects a JSON boolean (true/false), got"
            f" {val!r}"
        )
    elif isinstance(val, int) and val in (0, 1):
      out[k] = bool(val)
    else:
      return (
          f"error: parameter {k!r} expects a JSON boolean (true/false), got"
          f" {type(val).__name__}"
      )
  return out


class Reply:
  """Accumulates streamed deltas from one model turn."""

  def __init__(self) -> None:
    self.text: str = ""
    self.reasoning: str = ""
    self.calls: dict[int, dict[str, Any]] = {}
    self.extra: dict[str, Any] = {}
    self.finish: str | None = None
    self.input_tokens: int = 0
    self.output_tokens: int = 0
    self.cache_read_tokens: int = 0
    self._wire_bytes_sent: int = 0
    self._wire_bytes_received: int = 0
    self._usage_estimated: bool = False
    self._by_id: dict[str, int] = {}
    self._idx_to_key: dict[int, int] = {}
    self._call_order: dict[int, tuple[int, int]] = {}
    self._call_seq: int = 0
    self._last_key: int | None = None

  def add_delta(self, delta: dict[str, Any]) -> None:
    """Ingests one OpenAI Chat Completions delta dict."""
    content = delta.get("content")
    if isinstance(content, str):
      self.text += content
    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
    if isinstance(reasoning, str):
      self.reasoning += reasoning
    extra = {
        k: v
        for k, v in delta.items()
        if k not in DELTA_STANDARD_FIELDS and v is not None
    }
    if extra:
      self.extra = merge_extra(self.extra, extra)
    for part in delta.get("tool_calls") or ():
      if isinstance(part, dict):
        self.add_call_delta(part)

  def add_call_delta(self, part: dict[str, Any]) -> None:
    """Accumulates one streamed tool-call delta, preserving extra_content & index order."""
    call_id = part.get("id") or ""
    fn = part.get("function") if isinstance(part.get("function"), dict) else {}
    name = fn.get("name") or ""
    idx = part.get("index")
    if isinstance(idx, bool):
      idx = None

    if isinstance(idx, int):
      if call_id and call_id in self._by_id:
        key = self._by_id[call_id]
      elif idx in self._idx_to_key:
        cur_key = self._idx_to_key[idx]
        if (
            call_id
            and self.calls[cur_key]["id"]
            and self.calls[cur_key]["id"] != call_id
        ):
          key = max(self.calls) + 1
          self._idx_to_key[idx] = key
        else:
          key = cur_key
      else:
        key = idx if idx not in self.calls else max(self.calls) + 1
        self._idx_to_key[idx] = key
    elif call_id and call_id in self._by_id:
      key = self._by_id[call_id]
    elif (
        call_id
        or self._last_key is None
        or (name and self._starts_new_call(self.calls[self._last_key], name))
    ):
      key = (max(self.calls) + 1) if self.calls else 0
    else:
      key = self._last_key

    if key not in self.calls:
      self.calls[key] = {
          "id": "",
          "name": "",
          "arguments": "",
          "extra": {},
          "function_extra": {},
      }
      wire_idx = idx if isinstance(idx, int) else key
      self._call_order[key] = (wire_idx, self._call_seq)
      self._call_seq += 1
    if call_id:
      self._by_id[call_id] = key

    call = self.calls[key]
    call["id"] = call["id"] or call_id
    call["name"] = call["name"] or name
    raw_arg_delta = fn.get("arguments")
    if isinstance(raw_arg_delta, str):
      call["arguments"] += raw_arg_delta
    elif isinstance(raw_arg_delta, dict):
      call["arguments"] = json.dumps(raw_arg_delta, ensure_ascii=False)
    call_extra = {
        k: v
        for k, v in part.items()
        if k not in CALL_STANDARD_FIELDS and v is not None
    }
    if call_extra:
      call["extra"] = merge_extra(call["extra"], call_extra)
    fn_extra = {
        k: v
        for k, v in fn.items()
        if k not in FUNCTION_STANDARD_FIELDS and v is not None
    }
    if fn_extra:
      call["function_extra"] = merge_extra(call["function_extra"], fn_extra)
    self._last_key = key

  @staticmethod
  def _starts_new_call(call: dict[str, Any], name: str) -> bool:
    if not call["name"]:
      return False
    if name != call["name"]:
      return True
    try:
      return isinstance(json.loads(call["arguments"]), dict)
    except ValueError:
      return False

  def update_usage(self, usage: dict[str, Any] | None) -> None:
    """Extracts token counts from OpenAI or Anthropic usage dicts.

    Native Anthropic `usage.input_tokens` excludes `cache_read_input_tokens`
    and `cache_creation_input_tokens`; sums all three into total `input_tokens`
    so `session.usage` and `TokenTelemetry` match OpenAI/PLE accounting.
    """
    if not isinstance(usage, dict):
      return
    if "prompt_tokens" in usage and usage.get("prompt_tokens") is not None:
      inp = int(usage["prompt_tokens"])
    elif "input_tokens" in usage and usage.get("input_tokens") is not None:
      inp = (
          int(usage["input_tokens"])
          + int(usage.get("cache_read_input_tokens") or 0)
          + int(usage.get("cache_creation_input_tokens") or 0)
      )
    else:
      inp = None

    out = usage.get("completion_tokens")
    if out is None:
      out = usage.get("output_tokens")

    details = usage.get("prompt_tokens_details")
    cached = None
    if isinstance(details, dict):
      cached = details.get("cached_tokens")
    if cached is None:
      in_details = usage.get("input_tokens_details")
      if isinstance(in_details, dict):
        cached = in_details.get("cached_tokens")
    if cached is None:
      cached = usage.get("cache_read_input_tokens")

    if inp is not None:
      self.input_tokens = max(self.input_tokens, inp)
    if out is not None:
      self.output_tokens = max(self.output_tokens, int(out))
    if cached is not None:
      self.cache_read_tokens = max(self.cache_read_tokens, int(cached))

  def finalize_calls(self, turn_index: int) -> None:
    """Sorts calls by canonical protocol `index`, assigns synthetic IDs & cleans names."""
    ordered_items = sorted(
        self.calls.items(),
        key=lambda kv: self._call_order.get(kv[0], (kv[0], 0)),
    )
    self.calls = dict(ordered_items)
    for n, call in self.calls.items():
      call["id"] = call["id"] or f"call_{n}_{turn_index}"
      call["name"] = call["name"].split("<|")[0].strip()

  def to_message(self) -> dict[str, Any]:
    """Builds the assistant history message preserving Gemini & Claude fields."""
    msg: dict[str, Any] = {
        **copy.deepcopy(self.extra),
        "role": "assistant",
        "content": self.text or None,
    }
    if self.calls:
      msg["tool_calls"] = [
          {
              **copy.deepcopy(c["extra"]),
              "id": c["id"],
              "type": "function",
              "function": {
                  **copy.deepcopy(c["function_extra"]),
                  "name": c["name"],
                  "arguments": c["arguments"],
              },
          }
          for c in self.calls.values()
      ]
    if self.reasoning:
      msg["reasoning_content"] = self.reasoning
    return drop_thinking(msg, unless=is_signed_thinking)


def _strip_internal_keys(message: dict[str, Any]) -> dict[str, Any]:
  """Removes internal `_aegis_*` & Responses-only `output_items` before Chat Completions."""
  return {
      k: v
      for k, v in message.items()
      if not k.startswith("_aegis_") and k != "output_items"
  }


def _apply_cache_marker_to_message(msg: dict[str, Any]) -> dict[str, Any]:
  """Returns a deep copy of `msg` with ephemeral `cache_control`."""
  out = copy.deepcopy(msg)
  content = out.get("content")
  if isinstance(content, str) and content:
    out["content"] = [{
        "type": "text",
        "text": content,
        "cache_control": {"type": "ephemeral"},
    }]
  elif isinstance(content, list) and content:
    last = content[-1]
    if isinstance(last, dict):
      last["cache_control"] = {"type": "ephemeral"}
    else:
      out["cache_control"] = {"type": "ephemeral"}
  else:
    out["cache_control"] = {"type": "ephemeral"}
  return out


def mark_claude_cache_control(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
  """Applies up to 4 ephemeral `cache_control` breakpoints for Claude.

  Breakpoints:
    1. Last tool definition (if `tools` is non-empty)
    2. System message (index 0)
    3. Newest message (index `-1`)
    4. Mid/anchor message (`len(messages) - 3` when `len(messages) >= 4`)

  Never mutates caller inputs and never exceeds 4 total breakpoints.
  """
  out_msgs = [_strip_internal_keys(m) for m in messages]
  out_tools = copy.deepcopy(tools) if tools else None
  remaining = 4

  if out_tools:
    last_tool = out_tools[-1]
    if isinstance(last_tool, dict):
      last_tool["cache_control"] = {"type": "ephemeral"}
      remaining -= 1

  if not out_msgs:
    return out_msgs, out_tools

  marked_indices: list[int] = []
  candidates = [0, len(out_msgs) - 1]
  if len(out_msgs) >= 4:
    candidates.append(len(out_msgs) - 3)

  for idx in candidates:
    if remaining <= 0:
      break
    if idx < 0 or idx >= len(out_msgs) or idx in marked_indices:
      continue
    marked_indices.append(idx)
    out_msgs[idx] = _apply_cache_marker_to_message(out_msgs[idx])
    remaining -= 1

  return out_msgs, out_tools


def sanitize_tool_choice(
    tool_choice: Any, spec: ModelSpec, has_tools: bool
) -> Any:
  """Returns a safe `tool_choice` value respecting Vertex Claude restrictions."""
  if not has_tools:
    return None
  if tool_choice is None:
    return "auto"
  if spec.forbid_vertex_claude_params:
    if tool_choice in ("auto", "none"):
      return tool_choice
    return "auto"
  return tool_choice


def sanitize_tools(
    tools: list[dict[str, Any]] | None, spec: ModelSpec
) -> list[dict[str, Any]] | None:
  """Cleans tool schemas for provider compatibility."""
  if not tools:
    return None
  cleaned = copy.deepcopy(tools)
  for t in cleaned:
    fn = t.get("function") if isinstance(t, dict) else None
    if isinstance(fn, dict):
      if spec.forbid_vertex_claude_params:
        fn.pop("strict", None)
      params = fn.get("parameters")
      if isinstance(params, dict):
        params.pop("$schema", None)
  return cleaned


def _strip_nested_keys(obj: Any, forbidden: frozenset[str]) -> None:
  """Recursively removes `forbidden` keys from nested dicts/lists in place."""
  if isinstance(obj, dict):
    for k in list(obj.keys()):
      if k in forbidden:
        obj.pop(k, None)
      else:
        _strip_nested_keys(obj[k], forbidden)
  elif isinstance(obj, list):
    for item in obj:
      _strip_nested_keys(item, forbidden)


def build_openai_payload(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    spec: ModelSpec,
    model_name: str,
    max_output_tokens: int,
    token_limit_param: str = "max_completion_tokens",
    effort: str | None = None,
    tool_choice: Any = "auto",
    stream: bool = True,
    extra_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds an OpenAI-compatible `/chat/completions` JSON request payload."""
  clean_tools = sanitize_tools(tools, spec)
  if spec.uses_cache_control:
    wire_messages, wire_tools = mark_claude_cache_control(messages, clean_tools)
  else:
    wire_messages = [_strip_internal_keys(m) for m in messages]
    wire_tools = clean_tools

  payload: dict[str, Any] = {
      "model": model_name,
      "messages": wire_messages,
      token_limit_param: int(max_output_tokens),
      "stream": bool(stream),
  }
  if stream:
    payload["stream_options"] = {"include_usage": True}
  if wire_tools:
    payload["tools"] = wire_tools
    tc = sanitize_tool_choice(tool_choice, spec, has_tools=True)
    if tc is not None:
      payload["tool_choice"] = tc

  if effort and spec.effort_levels:
    if effort in spec.effort_levels:
      payload["reasoning_effort"] = effort
    elif spec.default_effort:
      payload["reasoning_effort"] = spec.default_effort

  if extra_params:
    for k, v in extra_params.items():
      if k in GEMINI_FORBIDDEN_PARAMS and spec.forbid_thinking_budget:
        continue
      if k in CLAUDE_FORBIDDEN_PARAMS and spec.forbid_vertex_claude_params:
        continue
      if (
          k == "thinking"
          and spec.forbid_vertex_claude_params
          and isinstance(v, dict)
          and (v.get("type") == "disabled" or "budget_tokens" in v)
      ):
        continue
      payload[k] = v

  # Defensive final guard scoped strictly to generation config fields
  # (NEVER mutates `tools` parameter schemas or user `messages`!).
  if spec.forbid_thinking_budget:
    for k in GEMINI_FORBIDDEN_PARAMS:
      payload.pop(k, None)
    for cfg_key in ("extra_body", "google", "generationConfig", "thinking_config", "thinkingConfig"):
      if cfg_key in payload:
        _strip_nested_keys(payload[cfg_key], GEMINI_FORBIDDEN_PARAMS)
  if spec.forbid_vertex_claude_params:
    for k in CLAUDE_FORBIDDEN_PARAMS:
      payload.pop(k, None)

  return payload


def build_responses_input(
    messages: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
  """Translates internal Chat-Completions-style messages to OpenAI Responses API.

  Returns `(instructions, input_items)` where `system` messages are joined into
  `instructions`, multimodal `image_url` blocks become `input_image` (with flat
  string `image_url`), `tool` messages become `function_call_output`, and
  assistant turns with saved `output_items` replay encrypted reasoning verbatim.
  """
  sys_parts: list[str] = []
  items: list[dict[str, Any]] = []

  for m in messages:
    role = m.get("role")
    if role == "system":
      txt = m.get("content")
      if isinstance(txt, str) and txt.strip():
        sys_parts.append(txt)
      continue

    if role == "tool":
      out = m.get("content")
      items.append({
          "type": "function_call_output",
          "call_id": m.get("tool_call_id") or "call_0",
          "output": (
              out
              if isinstance(out, str)
              else json.dumps(out if out is not None else "", ensure_ascii=False)
          ),
      })
      continue

    if role == "assistant":
      if isinstance(m.get("output_items"), list):
        calls_iter = iter(m.get("tool_calls") or ())
        for raw_item in m["output_items"]:
          if not isinstance(raw_item, dict):
            continue
          item = copy.deepcopy(raw_item)
          if item.get("type") == "function_call":
            call = next(calls_iter, None)
            if call:
              fn = call.get("function") or {}
              item["call_id"] = call.get("id") or item.get("call_id") or "call_0"
              item["name"] = fn.get("name") or item.get("name") or ""
              item["arguments"] = fn.get("arguments") or item.get("arguments") or "{}"
          items.append(item)
      else:
        content = m.get("content")
        if isinstance(content, str) and content:
          items.append({"role": "assistant", "content": content})
        for call in m.get("tool_calls") or ():
          fn = call.get("function") or {}
          items.append({
              "type": "function_call",
              "call_id": call.get("id") or "call_0",
              "name": fn.get("name") or "",
              "arguments": fn.get("arguments") or "{}",
          })
      continue

    # role == "user"
    content = m.get("content")
    if isinstance(content, str):
      items.append({"role": "user", "content": content})
    elif isinstance(content, list):
      parts: list[dict[str, Any]] = []
      for part in content:
        if not isinstance(part, dict):
          continue
        ptype = part.get("type")
        if ptype == "text":
          parts.append({"type": "input_text", "text": str(part.get("text") or "")})
        elif ptype == "image_url":
          img_obj = part.get("image_url")
          url = (
              img_obj.get("url")
              if isinstance(img_obj, dict)
              else (img_obj if isinstance(img_obj, str) else "")
          )
          if url:
            parts.append({"type": "input_image", "image_url": url})
        elif ptype in ("input_text", "input_image"):
          parts.append(copy.deepcopy(part))
      if parts:
        items.append({"role": "user", "content": parts})
    else:
      items.append({"role": "user", "content": str(content or "")})

  return "\n\n".join(sys_parts), items


def build_responses_payload(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    spec: ModelSpec,
    model_name: str,
    max_output_tokens: int,
    effort: str | None = None,
    tool_choice: Any = "auto",
    stream: bool = True,
) -> dict[str, Any]:
  """Builds an OpenAI `/v1/responses` JSON request payload."""
  instructions, input_items = build_responses_input(messages)
  clean_tools = sanitize_tools(tools, spec)

  payload: dict[str, Any] = {
      "model": model_name,
      "input": input_items,
      "max_output_tokens": int(max_output_tokens),
      "stream": bool(stream),
      "store": False,
      "include": ["reasoning.encrypted_content"],
  }
  if instructions:
    payload["instructions"] = instructions

  if clean_tools:
    resp_tools: list[dict[str, Any]] = []
    for t in clean_tools:
      fn = t.get("function") if isinstance(t, dict) else None
      if not isinstance(fn, dict):
        continue
      resp_tools.append({
          "type": "function",
          "name": fn["name"],
          "description": fn.get("description") or fn["name"],
          "parameters": (
              fn.get("parameters") or {"type": "object", "properties": {}}
          ),
          "strict": False,
      })
    if resp_tools:
      payload["tools"] = resp_tools
      tc = sanitize_tool_choice(tool_choice, spec, has_tools=True)
      if tc is not None:
        payload["tool_choice"] = tc

  if effort and spec.effort_levels:
    chosen = effort if effort in spec.effort_levels else spec.default_effort
    if chosen:
      payload["reasoning"] = {"effort": chosen}

  return payload


def build_anthropic_payload(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    spec: ModelSpec,
    model_name: str,
    max_output_tokens: int,
    effort: str | None = None,
    tool_choice: Any = "auto",
    stream: bool = True,
) -> dict[str, Any]:
  """Builds a native Anthropic `/v1/messages` request payload."""
  system_blocks: list[dict[str, Any]] = []
  anth_messages: list[dict[str, Any]] = []

  for m in messages:
    role = m.get("role")
    if role == "system":
      txt = m.get("content") or ""
      if isinstance(txt, str) and txt:
        system_blocks.append({"type": "text", "text": txt})
      continue

    if role == "assistant":
      blocks: list[dict[str, Any]] = []
      for tb in m.get("thinking_blocks") or ():
        if is_signed_thinking(tb):
          blocks.append(copy.deepcopy(tb))
      content = m.get("content")
      if isinstance(content, str) and content:
        blocks.append({"type": "text", "text": content})
      for tc in m.get("tool_calls") or ():
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        try:
          parsed = (
              json.loads(raw_args) if isinstance(raw_args, str) else raw_args
          )
          if not isinstance(parsed, dict):
            parsed = {}
        except ValueError:
          parsed = {}
        blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or "call_0",
            "name": fn.get("name") or "",
            "input": parsed,
        })
      if blocks:
        anth_messages.append({"role": "assistant", "content": blocks})
      continue

    if role == "tool":
      tool_content: list[dict[str, Any]] | str
      images = m.get("_aegis_images") or []
      text = m.get("content") if isinstance(m.get("content"), str) else ""
      if images:
        tool_content = []
        if text:
          tool_content.append({"type": "text", "text": text})
        for img in images:
          if img.get("label"):
            tool_content.append(
                {"type": "text", "text": f"[Image: {img['label']}]"}
            )
          tool_content.append({
              "type": "image",
              "source": {
                  "type": "base64",
                  "media_type": img["mime_type"],
                  "data": img["data_b64"],
              },
          })
      else:
        tool_content = text
      block = {
          "type": "tool_result",
          "tool_use_id": m.get("tool_call_id") or "call_0",
          "content": tool_content,
      }
      if (
          anth_messages
          and anth_messages[-1]["role"] == "user"
          and isinstance(anth_messages[-1]["content"], list)
      ):
        anth_messages[-1]["content"].append(block)
      else:
        anth_messages.append({"role": "user", "content": [block]})
      continue

    # role == "user"
    if m.get("_aegis_visual") and anth_messages:
      continue
    content = m.get("content")
    if isinstance(content, str):
      blocks = [{"type": "text", "text": content}]
    elif isinstance(content, list):
      blocks = []
      for item in content:
        if not isinstance(item, dict):
          continue
        if item.get("type") == "text":
          blocks.append({"type": "text", "text": item.get("text", "")})
        elif item.get("type") == "image_url":
          url = (item.get("image_url") or {}).get("url") or ""
          if url.startswith("data:") and ";base64," in url:
            header, b64 = url.split(";base64,", 1)
            mime = header[5:] or "image/png"
            blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": mime, "data": b64},
            })
    else:
      blocks = [{"type": "text", "text": str(content or "")}]
    if (
        anth_messages
        and anth_messages[-1]["role"] == "user"
        and isinstance(anth_messages[-1]["content"], list)
    ):
      anth_messages[-1]["content"].extend(blocks)
    else:
      anth_messages.append({"role": "user", "content": blocks})

  anth_tools: list[dict[str, Any]] = []
  for t in tools or ():
    fn = t.get("function") if isinstance(t, dict) else None
    if not isinstance(fn, dict):
      continue
    schema = copy.deepcopy(
        fn.get("parameters") or {"type": "object", "properties": {}}
    )
    schema.pop("$schema", None)
    anth_tools.append({
        "name": fn["name"],
        "description": fn.get("description") or fn["name"],
        "input_schema": schema,
    })

  remaining = 4
  if anth_tools:
    anth_tools[-1]["cache_control"] = {"type": "ephemeral"}
    remaining -= 1
  if system_blocks and remaining > 0:
    system_blocks[-1]["cache_control"] = {"type": "ephemeral"}
    remaining -= 1
  if anth_messages and remaining > 0:
    for idx in (len(anth_messages) - 1, len(anth_messages) - 3):
      if remaining <= 0:
        break
      if idx < 0 or (idx == len(anth_messages) - 3 and len(anth_messages) < 4):
        continue
      blocks = anth_messages[idx]["content"]
      if isinstance(blocks, list) and blocks and isinstance(blocks[-1], dict):
        if "cache_control" not in blocks[-1]:
          blocks[-1]["cache_control"] = {"type": "ephemeral"}
          remaining -= 1

  payload: dict[str, Any] = {
      "model": model_name,
      "max_tokens": int(max_output_tokens),
      "messages": anth_messages,
      "stream": bool(stream),
  }
  if system_blocks:
    payload["system"] = system_blocks
  if anth_tools:
    payload["tools"] = anth_tools
    tc = sanitize_tool_choice(tool_choice, spec, has_tools=True)
    if tc == "none":
      payload["tool_choice"] = {"type": "none"}
    elif tc == "auto":
      payload["tool_choice"] = {"type": "auto"}
  if effort and spec.effort_levels and effort in spec.effort_levels:
    payload["output_config"] = {"effort": effort}

  return payload


def append_tool_results(
    messages: list[dict[str, Any]],
    call_results: list[tuple[str, Any]],
    *,
    api_style: str = "openai",
    time_footer: str = "",
) -> None:
  """Appends tool results while keeping valid multimodal message ordering."""
  collected_images: list[dict[str, str]] = []

  for idx, (call_id, res) in enumerate(call_results):
    if isinstance(res, str):
      text = res
      images = []
    else:
      text = res.text if hasattr(res, "text") else str(res)
      images = list(getattr(res, "images", None) or [])

    if time_footer and idx == len(call_results) - 1:
      text = f"{text}\n{time_footer}"

    img_dicts = [
        {
            "data_b64": img.data_b64,
            "mime_type": img.mime_type,
            "label": getattr(img, "label", "") or "",
        }
        for img in images
        if getattr(img, "data_b64", "")
    ]

    msg: dict[str, Any] = {
        "role": "tool",
        "tool_call_id": call_id,
        "content": text,
    }
    if img_dicts:
      if api_style == "anthropic":
        msg["_aegis_images"] = img_dicts
      else:
        collected_images.extend(img_dicts)
    messages.append(msg)

  if collected_images and api_style != "anthropic":
    parts: list[dict[str, Any]] = []
    for img in collected_images:
      label = img["label"] or "rendered visual"
      parts.append({"type": "text", "text": f"[Visual inspection: {label}]"})
      parts.append({
          "type": "image_url",
          "image_url": {
              "url": f"data:{img['mime_type']};base64,{img['data_b64']}"
          },
      })
    messages.append({
        "role": "user",
        "content": parts,
        "_aegis_visual": True,
    })


def classify_stream_error(error: Any) -> LLMError:
  """Classifies an in-stream error object as retryable transient cut vs bad request.

  Checks transient HTTP/gRPC quota/rate-limit/5xx statuses BEFORE `CONTEXT_FULL_RE`
  so an in-stream 429 `"Quota exceeded for metric 'Input tokens per minute'"`
  retries with backoff instead of triggering a destructive compaction loop!
  """
  if isinstance(error, dict):
    msg = str(error.get("message") or error)
    err_type = error.get("type")
    err_code = error.get("code")
    err_status = error.get("status")
  else:
    msg = str(error)
    err_type = None
    err_code = None
    err_status = None

  code_int: int | None = None
  if isinstance(err_code, int):
    code_int = err_code
  elif isinstance(err_code, str) and err_code.isdigit():
    code_int = int(err_code)

  if BILLING_EXHAUSTED_RE.search(msg):
    return LLMError(f"billing/credit exhaustion (non-retryable): {msg}")

  if (
      code_int in (408, 409, 429)
      or (code_int is not None and code_int >= 500)
      or str(err_type or "").lower() in TRANSIENT_ERROR_TYPES
      or str(err_status or "").lower() in TRANSIENT_ERROR_TYPES
      or TRANSIENT_QUOTA_RE.search(msg)
  ):
    return StreamCut(f"stream reported transient error: {msg}")
  if ({err_type, err_code} & BAD_REQUEST_TYPES) or CONTEXT_FULL_RE.search(msg):
    return StreamBadRequest(msg)
  return StreamCut(f"stream reported error: {msg}")


class LLMClient:
  """Async httpx streaming client supporting OpenAI-compat & Anthropic SSE."""

  def __init__(
      self,
      cfg: HarnessConfig,
      telemetry: TokenTelemetry | None = None,
      transport: httpx.AsyncBaseTransport | None = None,
      retry_waits: tuple[float, ...] = RETRY_WAITS,
      max_retry_total_sec: float | None = None,
      stream_idle_stall_sec: float = STREAM_IDLE_STALL_SEC,
  ):
    self.cfg = cfg
    self.spec: ModelSpec = cfg.spec
    self.model_name: str = cfg.model_name
    self.api_style: str = cfg.api_style
    self.telemetry = telemetry or TokenTelemetry(cfg.spec)
    self._retry_waits = retry_waits
    self._custom_retry_waits = retry_waits is not RETRY_WAITS
    self._max_retry_total_sec = (
        MAX_RETRY_TOTAL_SEC
        if max_retry_total_sec is None
        else max(0.0, float(max_retry_total_sec))
    )
    self._stream_idle_stall_sec = max(0.01, float(stream_idle_stall_sec))

    self.output_ceiling: int = cfg.max_output_tokens
    self.max_output: int = cfg.max_output_tokens
    self.context_window: int | None = cfg.spec.context_window
    self.last_prompt_tokens: int = 0
    self.token_limit_param: str = "max_completion_tokens"
    self.effort_supported: bool = bool(cfg.spec.effort_levels)
    self._effort_cap: str | None = None
    self._last_sent_effort: str | None = None
    self.use_responses: bool = (
        bool(cfg.spec.use_responses_api) and self.api_style == "openai"
    )

    timeout = httpx.Timeout(connect=30.0, read=1200.0, write=60.0, pool=30.0)
    self._http = httpx.AsyncClient(timeout=timeout, transport=transport)

  async def aclose(self) -> None:
    await self._http.aclose()

  @property
  def total_prompt_tokens(self) -> int:
    """Cumulative input/prompt tokens consumed across all calls."""
    return self.telemetry.total.input_tokens

  def endpoint_url_and_headers(self) -> tuple[str, dict[str, str]]:
    """Returns `(url, headers)` for the configured API style."""
    if self.api_style == "anthropic":
      base = (
          self.cfg.anthropic_base_url or self.cfg.model_base_url
      ).rstrip("/")
      if base.endswith("/v1/messages"):
        url = base
      elif base.endswith("/v1"):
        url = f"{base}/messages"
      else:
        url = f"{base}/v1/messages"
      key = self.cfg.anthropic_api_key or self.cfg.model_api_key
      headers = {
          "Content-Type": "application/json",
          "anthropic-version": "2023-06-01",
      }
      if key:
        headers["x-api-key"] = key
      return url, headers

    base = self.cfg.model_base_url.rstrip("/")
    if self.use_responses:
      if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
      if base.endswith("/responses"):
        url = base
      else:
        url = f"{base}/responses"
    elif base.endswith("/chat/completions"):
      url = base
    else:
      url = f"{base}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if self.cfg.model_api_key:
      headers["Authorization"] = f"Bearer {self.cfg.model_api_key}"
    return url, headers

  def room(self) -> int | None:
    if not self.context_window or not self.last_prompt_tokens:
      return None
    return self.context_window - self.last_prompt_tokens - CONTEXT_MARGIN

  def output_limit(self) -> int:
    avail = self.room()
    if avail is None:
      return self.output_ceiling
    return max(MIN_OUTPUT_TOKENS, min(self.output_ceiling, avail))

  def learn_context(self, error: str) -> bool:
    win = WINDOW_RE.search(error)
    prompt = PROMPT_RE.search(error)
    if win:
      self.context_window = int(next(g for g in win.groups() if g))
    if prompt:
      self.last_prompt_tokens = int(next(g for g in prompt.groups() if g))
    return bool(prompt and self.context_window)

  def _use_responses(self, error: str) -> bool:
    if (
        self.use_responses
        or self.api_style != "openai"
        or self.spec.family not in ("openai", "unknown")
        or not RESPONSES_ONLY_RE.search(error)
    ):
      return False
    self.use_responses = True
    return True

  def _use_max_tokens(self, error: str) -> bool:
    if (
        self.token_limit_param != "max_completion_tokens"
        or "max_completion_tokens" not in error
        or not UNSUPPORTED_RE.search(error)
    ):
      return False
    self.token_limit_param = "max_tokens"
    return True

  def _clamp_effort(self, error: str) -> bool:
    if self._effort_cap == "high":
      return False
    mentions_effort = bool(
        re.search(
            r"reasoning[._]effort|invalid.?value|supported values", error, re.I
        )
    )
    if mentions_effort and (
        re.search(r"\bxhigh\b", error, re.I)
        or self._last_sent_effort == "xhigh"
    ):
      self._effort_cap = "high"
      return True
    return False

  def _drop_effort(self, error: str) -> bool:
    if not self.effort_supported or not re.search(
        r"reasoning[._]effort|output_config", error, re.I
    ):
      return False
    self.effort_supported = False
    return True

  def _shrink_output(self, error: str) -> bool:
    if UNSUPPORTED_RE.search(error):
      return False
    excl = re.search(r"(\d+)\s*\(exclusive\)", error)
    stated = re.search(
        r"at most (\d+)|(\d+), which is the maximum|maximum (?:allowed"
        r" )?(?:number of )?(?:output|completion) tokens (?:is |of )?(\d+)",
        error,
        re.I,
    )
    if excl:
      new_lim = int(excl.group(1)) - 1
    elif stated:
      new_lim = int(next(g for g in stated.groups() if g))
    elif re.search(
        r"max_?(completion_)?tokens|maxOutputTokens|output tokens", error, re.I
    ):
      new_lim = self.max_output // 2
    else:
      return False
    if new_lim >= self.max_output or new_lim < MIN_OUTPUT_TOKENS:
      return False
    self.output_ceiling = new_lim
    return True

  async def _remedy(
      self,
      error: str,
      on_context_full: Callable[[str], Awaitable[bool]] | None = None,
      messages: list[dict[str, Any]] | None = None,
      session: Any = None,
  ) -> bool:
    if THINKING_SIGNATURE_RE.search(error) and messages is not None:
      stripped = strip_all_thinking_blocks(messages)
      if stripped > 0:
        if session is not None:
          await session.log(
              f"llm: stripped {stripped} thinking_blocks after 400 signature"
              " binding error; retrying cleanly"
          )
        return True
    if CONTEXT_FULL_RE.search(error):
      sent = self.max_output
      measured = self.learn_context(error)
      avail = self.room()
      if (
          measured
          and avail is not None
          and avail >= MIN_OUTPUT_TOKENS
          and self.output_limit() < sent
      ):
        return True
      if on_context_full is not None and await on_context_full(error):
        return True
      if not measured and self.output_limit() < sent:
        return True
      return False
    return (
        self._use_responses(error)
        or self._use_max_tokens(error)
        or self._clamp_effort(error)
        or self._drop_effort(error)
        or self._shrink_output(error)
    )

  async def _stream_once(
      self,
      *,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]] | None,
      effort: str | None,
      tool_choice: Any,
      session: Any,
      reserve: float,
      head: str | None,
  ) -> Reply:
    self.max_output = self.output_limit()
    active_effort = effort if self.effort_supported else None
    if active_effort == "xhigh" and self._effort_cap == "high":
      active_effort = "high"
    self._last_sent_effort = active_effort
    url, headers = self.endpoint_url_and_headers()

    if self.api_style == "anthropic":
      payload = build_anthropic_payload(
          messages=messages,
          tools=tools,
          spec=self.spec,
          model_name=self.model_name,
          max_output_tokens=self.max_output,
          effort=active_effort,
          tool_choice=tool_choice,
          stream=True,
      )
    elif self.use_responses:
      payload = build_responses_payload(
          messages=messages,
          tools=tools,
          spec=self.spec,
          model_name=self.model_name,
          max_output_tokens=self.max_output,
          effort=active_effort,
          tool_choice=tool_choice,
          stream=True,
      )
    else:
      payload = build_openai_payload(
          messages=messages,
          tools=tools,
          spec=self.spec,
          model_name=self.model_name,
          max_output_tokens=self.max_output,
          token_limit_param=self.token_limit_param,
          effort=active_effort,
          tool_choice=tool_choice,
          stream=True,
      )

    payload_raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    payload_bytes = len(payload_raw)

    reply = Reply()
    reply._wire_bytes_sent = payload_bytes
    left = session.time_left() if session is not None else None
    if left is None:
      call_timeout: float | None = MAX_SINGLE_CALL_SEC
    else:
      call_timeout = min(MAX_SINGLE_CALL_SEC, max(0.1, left - reserve))

    async def _read_stream() -> None:
      async with self._http.stream(
          "POST", url, headers=headers, content=payload_raw
      ) as resp:
        if resp.status_code >= 400:
          body_bytes = await resp.aread()
          body_text = body_bytes.decode("utf-8", "replace")[:2000]
          retry_after = _parse_retry_after(resp.headers.get("retry-after"))
          raise HTTPStatusError(
              resp.status_code, body_text, retry_after=retry_after
          )
        if self.api_style == "anthropic":
          await self._parse_anthropic_sse(resp, reply)
        elif self.use_responses:
          await self._parse_responses_sse(resp, reply)
        else:
          await self._parse_openai_sse(resp, reply)

    try:
      await asyncio.wait_for(_read_stream(), timeout=call_timeout)
    except (
        asyncio.TimeoutError,
        asyncio.CancelledError,
        taskbridge.Cancelled,
    ) as exc:
      if head is not None and session is not None:
        partial = visible_text(head + reply.text)
        if partial:
          session.final_message = partial
      if isinstance(exc, (asyncio.CancelledError, taskbridge.Cancelled)):
        raise
      _apply_aborted_wire_usage(reply, payload_bytes)
      raise CutOff(reply=reply) from None
    except StreamCut as exc:
      if exc.reply is None:
        exc.reply = reply
      _apply_aborted_wire_usage(exc.reply, payload_bytes)
      raise
    except (httpx.HTTPError, httpx.StreamError) as exc:
      _apply_aborted_wire_usage(reply, payload_bytes)
      raise StreamCut(
          f"HTTP stream interrupted: {type(exc).__name__}: {exc}",
          reply=reply,
      ) from exc

    reply.finalize_calls(len(messages))
    return reply

  async def _iter_sse_events(
      self, resp: httpx.Response, reply: Reply | None = None
  ):
    """Spec-compliant multiline SSE `data:` event iterator with stall watchdog."""
    buf: list[str] = []
    last_semantic = time.monotonic()
    line_iter = resp.aiter_lines().__aiter__()
    while True:
      remaining = self._stream_idle_stall_sec - (time.monotonic() - last_semantic)
      if remaining <= 0:
        raise StreamCut(
            f"stream stalled for >{int(self._stream_idle_stall_sec)}s without"
            " semantic events",
            reply=reply,
            stalled=True,
        )
      try:
        line = await asyncio.wait_for(anext(line_iter), timeout=remaining)
      except StopAsyncIteration:
        break
      except asyncio.TimeoutError:
        raise StreamCut(
            f"stream stalled for >{int(self._stream_idle_stall_sec)}s without"
            " semantic events",
            reply=reply,
            stalled=True,
        ) from None
      if reply is not None:
        reply._wire_bytes_received += len(line.encode("utf-8")) + 1
      if time.monotonic() - last_semantic > self._stream_idle_stall_sec:
        raise StreamCut(
            f"stream stalled for >{int(self._stream_idle_stall_sec)}s without"
            " semantic events",
            reply=reply,
            stalled=True,
        )
      if line == "":
        if buf:
          payload = "\n".join(buf)
          buf.clear()
          if payload:
            last_semantic = time.monotonic()
            yield payload
        continue
      if line.startswith(":"):
        continue
      if line.startswith("data:"):
        val = line[5:]
        if val.startswith(" "):
          val = val[1:]
        buf.append(val)
    if buf:
      payload = "\n".join(buf)
      if payload:
        yield payload

  async def _parse_openai_sse(
      self, resp: httpx.Response, reply: Reply
  ) -> None:
    content_type = (resp.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
      raw_body = await resp.aread()
      reply._wire_bytes_received += len(raw_body)
      data = json.loads(raw_body.decode("utf-8", "replace"))
      if "error" in data and data["error"]:
        raise classify_stream_error(data["error"])
      reply.update_usage(data.get("usage"))
      choices = data.get("choices") or []
      if choices:
        choice = choices[0]
        msg = choice.get("message") or {}
        reply.add_delta(msg)
        fr = choice.get("finish_reason")
        if fr:
          reply.finish = fr
        elif reply.calls:
          reply.finish = "tool_calls"
        elif reply.text or reply.reasoning:
          reply.finish = "stop"
      return

    corrupt_chunks = 0
    async for raw in self._iter_sse_events(resp, reply):
      stripped = raw.strip()
      if not stripped:
        continue
      if stripped == "[DONE]":
        break
      try:
        chunk = json.loads(stripped)
      except ValueError:
        corrupt_chunks += 1
        continue
      if not isinstance(chunk, dict):
        continue
      if chunk.get("error"):
        raise classify_stream_error(chunk["error"])
      reply.update_usage(chunk.get("usage"))
      choices = chunk.get("choices") or []
      if not choices:
        continue
      choice = choices[0]
      if choice.get("finish_reason"):
        reply.finish = choice["finish_reason"]
      delta = choice.get("delta")
      if isinstance(delta, dict):
        reply.add_delta(delta)

    if corrupt_chunks > 0 and (reply.finish is None or reply.calls):
      raise StreamCut(
          f"SSE stream contained {corrupt_chunks} malformed JSON event(s)",
          reply=reply,
      )

  def _populate_responses_reply(
      self,
      reply: Reply,
      done: dict[str, Any],
      fallback_items: list[dict[str, Any]],
      *,
      completed: bool,
  ) -> None:
    raw_output = done.get("output")
    items = [
        item
        for item in (
            raw_output
            if isinstance(raw_output, list) and raw_output
            else fallback_items
        )
        if isinstance(item, dict)
    ]
    if items:
      reply.extra["output_items"] = items
      assembled_text = "".join(
          str(part.get("text") or "")
          for item in items
          if item.get("type") == "message"
          for part in (item.get("content") or ())
          if isinstance(part, dict) and part.get("type") == "output_text"
      )
      if assembled_text:
        reply.text = assembled_text
      fn_items = [i for i in items if i.get("type") == "function_call"]
      if fn_items:
        reply.calls.clear()
        for idx, item in enumerate(fn_items):
          reply.calls[idx] = {
              "id": str(item.get("call_id") or item.get("id") or ""),
              "name": str(item.get("name") or ""),
              "arguments": str(item.get("arguments") or ""),
              "extra": {},
              "function_extra": {},
          }
    reply.update_usage(done.get("usage"))
    if completed:
      reply.finish = "tool_calls" if reply.calls else "stop"
    else:
      reason = (done.get("incomplete_details") or {}).get("reason")
      reply.finish = "content_filter" if reason == "content_filter" else "length"

  async def _parse_responses_sse(
      self, resp: httpx.Response, reply: Reply
  ) -> None:
    content_type = (resp.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
      data = json.loads((await resp.aread()).decode("utf-8", "replace"))
      if data.get("error"):
        raise classify_stream_error(data["error"])
      status = str(data.get("status") or "completed")
      if status == "failed":
        reply.update_usage(data.get("usage"))
        raise classify_stream_error(data.get("error") or data)
      self._populate_responses_reply(
          reply, data, [], completed=(status == "completed")
      )
      return

    done_items: list[dict[str, Any]] = []
    calls_by_item_id: dict[str, int] = {}

    async for raw in self._iter_sse_events(resp, reply):
      stripped = raw.strip()
      if not stripped:
        continue
      if stripped == "[DONE]":
        break
      try:
        event = json.loads(stripped)
      except ValueError:
        continue
      if not isinstance(event, dict):
        continue
      etype = str(event.get("type") or "")
      if etype == "response.output_text.delta":
        delta = event.get("delta")
        if isinstance(delta, str):
          reply.text += delta
      elif etype == "response.output_item.added":
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "function_call":
          idx = len(reply.calls)
          item_id = str(item.get("id") or "")
          if item_id:
            calls_by_item_id[item_id] = idx
          reply.calls[idx] = {
              "id": str(item.get("call_id") or item_id or ""),
              "name": str(item.get("name") or ""),
              "arguments": str(item.get("arguments") or ""),
              "extra": {},
              "function_extra": {},
          }
      elif etype == "response.function_call_arguments.delta":
        item_id = str(event.get("item_id") or "")
        delta = event.get("delta") or ""
        if item_id in calls_by_item_id and isinstance(delta, str):
          reply.calls[calls_by_item_id[item_id]]["arguments"] += delta
      elif etype == "response.output_item.done":
        item = event.get("item")
        if isinstance(item, dict):
          done_items.append(item)
          if item.get("type") == "function_call":
            item_id = str(item.get("id") or "")
            idx = calls_by_item_id.get(item_id, len(reply.calls))
            if item_id:
              calls_by_item_id[item_id] = idx
            reply.calls[idx] = {
                "id": str(item.get("call_id") or item_id or ""),
                "name": str(item.get("name") or ""),
                "arguments": str(item.get("arguments") or ""),
                "extra": {},
                "function_extra": {},
            }
      elif etype in ("error", "response.failed"):
        resp_obj = event.get("response") if isinstance(event.get("response"), dict) else {}
        reply.update_usage(resp_obj.get("usage"))
        err = resp_obj.get("error") or event.get("error") or event
        classified = classify_stream_error(err)
        if isinstance(classified, StreamCut):
          classified.reply = reply
        raise classified
      elif etype in ("response.completed", "response.incomplete"):
        done = event.get("response") if isinstance(event.get("response"), dict) else {}
        self._populate_responses_reply(
            reply,
            done,
            done_items,
            completed=(etype == "response.completed"),
        )
        break

  async def _parse_anthropic_sse(
      self, resp: httpx.Response, reply: Reply
  ) -> None:
    content_type = (resp.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
      data = json.loads((await resp.aread()).decode("utf-8", "replace"))
      if data.get("type") == "error" or data.get("error"):
        raise classify_stream_error(data.get("error") or data)
      reply.update_usage(data.get("usage"))
      thinking_accum: list[dict[str, Any]] = []
      for idx, cb in enumerate(data.get("content") or ()):
        if not isinstance(cb, dict):
          continue
        ctype = cb.get("type")
        if ctype == "text":
          reply.text += cb.get("text") or ""
        elif ctype == "tool_use":
          reply.add_call_delta({
              "index": idx,
              "id": cb.get("id") or "",
              "function": {
                  "name": cb.get("name") or "",
                  "arguments": json.dumps(
                      cb.get("input") if isinstance(cb.get("input"), dict) else {},
                      ensure_ascii=False,
                  ),
              },
          })
        elif ctype in ("thinking", "redacted_thinking"):
          thinking_accum = merge_thinking_blocks(thinking_accum, [cb])
      if thinking_accum:
        reply.extra["thinking_blocks"] = thinking_accum
      sr = data.get("stop_reason")
      if sr:
        reply.finish = "length" if sr == "max_tokens" else sr
      elif reply.calls:
        reply.finish = "tool_use"
      elif reply.text:
        reply.finish = "end_turn"
      return

    blocks_by_idx: dict[int, dict[str, Any]] = {}
    thinking_accum = []

    async for raw in self._iter_sse_events(resp, reply):
      stripped = raw.strip()
      if not stripped:
        continue
      try:
        event = json.loads(stripped)
      except ValueError:
        continue
      if not isinstance(event, dict):
        continue
      etype = event.get("type")
      if etype == "error":
        raise classify_stream_error(event.get("error") or event)
      elif etype == "message_start":
        msg = event.get("message") or {}
        reply.update_usage(msg.get("usage"))
      elif etype == "content_block_start":
        idx = int(event.get("index", len(blocks_by_idx)))
        cb = event.get("content_block") or {}
        blocks_by_idx[idx] = dict(cb)
        if cb.get("type") == "tool_use":
          reply.add_call_delta({
              "index": idx,
              "id": cb.get("id") or "",
              "function": {"name": cb.get("name") or "", "arguments": ""},
          })
        elif cb.get("type") in ("thinking", "redacted_thinking"):
          thinking_accum = merge_thinking_blocks(thinking_accum, [cb])
      elif etype == "content_block_delta":
        idx = int(event.get("index", 0))
        delta = event.get("delta") or {}
        dtype = delta.get("type")
        if dtype == "text_delta":
          reply.text += delta.get("text") or ""
        elif dtype == "input_json_delta":
          reply.add_call_delta({
              "index": idx,
              "function": {"arguments": delta.get("partial_json") or ""},
          })
        elif dtype == "thinking_delta":
          thinking_accum = merge_thinking_blocks(
              thinking_accum,
              [{"type": "thinking", "thinking": delta.get("thinking") or ""}],
          )
        elif dtype == "signature_delta":
          thinking_accum = merge_thinking_blocks(
              thinking_accum,
              [{"type": "thinking", "signature": delta.get("signature") or ""}],
          )
      elif etype == "message_delta":
        delta = event.get("delta") or {}
        sr = delta.get("stop_reason")
        if sr:
          reply.finish = "length" if sr == "max_tokens" else sr
        reply.update_usage(event.get("usage"))
      elif etype == "message_stop":
        break

    if thinking_accum:
      reply.extra["thinking_blocks"] = thinking_accum

  async def _record_reply_usage(
      self, reply: Reply | None, phase: str, session: Any
  ) -> None:
    if reply is None:
      return
    if not (
        reply.input_tokens or reply.output_tokens or reply.cache_read_tokens
    ):
      return
    estimated = bool(getattr(reply, "_usage_estimated", False))
    if not estimated and reply.input_tokens > 0:
      self.last_prompt_tokens = reply.input_tokens
    self.telemetry.record(
        phase,
        reply.input_tokens,
        reply.output_tokens,
        reply.cache_read_tokens,
    )
    if session is not None:
      if estimated:
        await session.log(
            f"llm[{phase}]: recorded estimated aborted wire usage"
            f" (in~{reply.input_tokens:,}, out~{reply.output_tokens:,})"
        )
      else:
        await session.usage(
            self.model_name,
            reply.input_tokens,
            reply.output_tokens,
            reply.cache_read_tokens,
        )

  async def complete(
      self,
      *,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]] | None,
      session: Any,
      phase: str = "solve",
      effort: str | None = None,
      tool_choice: Any = "auto",
      reserve: float = 180.0,
      head: str | None = None,
      on_context_full: Callable[[str], Awaitable[bool]] | None = None,
  ) -> Reply:
    """Streams one completion with jittered retries, Retry-After, stall cap & wire accounting."""
    waits = iter(self._retry_waits)
    retry_started_at = time.monotonic()
    last_heartbeat = retry_started_at
    current_effort = effort
    consecutive_stall_cuts = 0
    while True:
      retry_after_hint: float | None = None
      try:
        reply = await self._stream_once(
            messages=messages,
            tools=tools,
            effort=current_effort,
            tool_choice=tool_choice,
            session=session,
            reserve=reserve,
            head=head,
        )
        if reply.finish is None:
          _apply_aborted_wire_usage(reply, reply._wire_bytes_sent)
          raise StreamCut(
              "stream ended before reporting a finish_reason", reply=reply
          )
        await self._record_reply_usage(reply, phase, session)
        return reply
      except CutOff as exc:
        await self._record_reply_usage(exc.reply, phase, session)
        raise
      except HTTPStatusError as exc:
        if exc.status_code == 413 and await self._remedy(
            f"request too large (HTTP 413): context length exceeded; {exc.body}",
            on_context_full,
            messages=messages,
            session=session,
        ):
          continue
        if exc.status_code == 400 and await self._remedy(
            exc.body,
            on_context_full,
            messages=messages,
            session=session,
        ):
          continue
        if BILLING_EXHAUSTED_RE.search(exc.body):
          raise
        if not (exc.status_code in (408, 409, 429) or exc.status_code >= 500):
          raise
        consecutive_stall_cuts = 0
        retry_after_hint = exc.retry_after
        failure: Exception = exc
      except StreamBadRequest as exc:
        if await self._remedy(
            str(exc),
            on_context_full,
            messages=messages,
            session=session,
        ):
          continue
        raise
      except StreamCut as exc:
        await self._record_reply_usage(exc.reply, phase, session)
        is_stall = bool(exc.stalled) or ("stream stalled" in str(exc).lower())
        if is_stall:
          consecutive_stall_cuts += 1
          if consecutive_stall_cuts > MAX_STREAM_STALL_RETRIES:
            if session is not None:
              await session.log(
                  f"llm[{phase}]: aborting after {MAX_STREAM_STALL_RETRIES}"
                  f" consecutive stream-stall retries ({str(exc)[:200]})"
              )
            raise
        else:
          consecutive_stall_cuts = 0
        lowered = step_down_effort(self.spec, current_effort)
        if lowered and lowered != current_effort:
          if session is not None:
            await session.log(
                f"llm[{phase}]: stepping down effort {current_effort} ->"
                f" {lowered} after StreamCut"
            )
          current_effort = lowered
        failure = exc

      elapsed_retry = time.monotonic() - retry_started_at
      if elapsed_retry >= self._max_retry_total_sec:
        raise failure

      base_wait = next(waits, None)
      if base_wait is None:
        if self._custom_retry_waits:
          raise failure
        base_wait = 90.0

      if retry_after_hint is not None:
        wait = max(0.05, min(180.0, retry_after_hint))
      elif self._custom_retry_waits:
        wait = float(base_wait)
      else:
        wait = max(1.0, float(base_wait) * random.uniform(0.8, 1.2))

      left = session.time_left() if session is not None else None
      if left is not None and left - wait < reserve:
        if session is not None:
          await session.log(
              f"llm[{phase}]: failed ({str(failure)[:250]}); no time to wait"
              f" {wait:.1f}s"
          )
        raise OutOfTime(str(failure)[:300]) from failure
      if session is not None:
        await session.log(
            f"llm[{phase}]: transient error ({str(failure)[:250]}); retrying in"
            f" {wait:.1f}s"
        )
        now = time.monotonic()
        if now - last_heartbeat >= 300.0:
          last_heartbeat = now
          await session.log(
              f"llm[{phase}]: outage-retry heartbeat (elapsed"
              f" {int(now - retry_started_at)}s)"
          )
      await asyncio.sleep(wait)
