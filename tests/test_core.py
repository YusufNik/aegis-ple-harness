"""Unit tests for AEGIS-PLE core runtime (config, LLM client, MCP, context, orchestrator, cancel)."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx

from aegis.config import (
    HarnessConfig,
    TokenTelemetry,
    resolve_model_spec,
    select_effort,
    step_down_effort,
)
from aegis.context import ConstraintLedger, ContextManager
from aegis.llm_client import (
    LLMClient,
    Reply,
    append_tool_results,
    build_anthropic_payload,
    build_openai_payload,
    build_responses_input,
    build_responses_payload,
    parse_tool_arguments,
)
from aegis.mcp_client import (
    MCPManager,
    _format_mcp_result,
    is_mutating_tool_name,
    is_tool_read_only,
)
from aegis.orchestrator import (
    AegisOrchestrator,
    INTAKE_SYSTEM_PROMPT,
    MAX_VERIFIER_TURNS,
    VERIFIER_SYSTEM_PROMPT,
    WORKER_SYSTEM_PROMPT,
    _is_pass_verdict,
    is_trivial_task,
)
from aegis.tools import ImageBlock, ToolResult
import serve
import taskbridge


class FakeSession:
  """In-memory mock matching `taskbridge.Session` / `TaskSession`."""

  def __init__(
      self,
      instruction: str = "Create /app/hello.txt with HELLO",
      workdir: str = "/app",
      time_left_sec: float | None = 3600.0,
      mcp_servers: list[dict[str, Any]] | None = None,
  ):
    self.instruction = instruction
    self.workdir = workdir
    self.limits: dict[str, Any] = {
        "agent_timeout_sec": time_left_sec or 3600,
        "exec_timeout_sec": 600,
    }
    self.mcp_servers: list[dict[str, Any]] = mcp_servers or []
    self.final_message: str = ""
    self._time_left = time_left_sec
    self.files: dict[str, bytes] = {}
    self.logs: list[str] = []
    self.usages: list[tuple[str, int, int, int]] = []
    self.http_handler: Any = None
    self.exec_handler: Any = None

  def time_left(self) -> float | None:
    return self._time_left

  async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]:
    if self.exec_handler is not None:
      return await self.exec_handler(command, timeout_sec)
    return {
        "ok": True,
        "exit_code": 0,
        "output": "\n".join(sorted(self.files.keys())),
        "truncated": False,
        "timed_out": False,
    }

  async def read_file(self, path: str) -> bytes:
    if path not in self.files:
      raise taskbridge.TaskError(f"file not found: {path}")
    return self.files[path]

  async def write_file(
      self, path: str, data: bytes | str, append: bool = False
  ) -> int:
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if append and path in self.files:
      self.files[path] += raw
    else:
      self.files[path] = raw
    return len(self.files[path])

  async def http(
      self,
      url: str,
      method: str = "POST",
      headers: dict[str, str] | None = None,
      body: bytes = b"",
      timeout_sec: int = 120,
  ) -> dict[str, Any]:
    assert self.http_handler is not None, "http_handler not configured"
    return await self.http_handler(url, method, headers or {}, body, timeout_sec)

  async def log(self, text: str) -> None:
    self.logs.append(text)

  async def usage(
      self,
      model: str,
      input_tokens: int = 0,
      output_tokens: int = 0,
      cache_read_tokens: int = 0,
  ) -> None:
    self.usages.append((model, input_tokens, output_tokens, cache_read_tokens))


def _count_cache_controls(obj: Any) -> int:
  if isinstance(obj, dict):
    total = 1 if "cache_control" in obj else 0
    return total + sum(_count_cache_controls(v) for v in obj.values())
  if isinstance(obj, list):
    return sum(_count_cache_controls(v) for v in obj)
  return 0


def _sample_tools() -> list[dict[str, Any]]:
  return [
      {
          "type": "function",
          "function": {
              "name": "read_file",
              "description": "Read a file",
              "strict": True,
              "parameters": {
                  "$schema": "http://json-schema.org/draft-07/schema#",
                  "type": "object",
                  "properties": {"path": {"type": "string"}},
                  "required": ["path"],
              },
          },
      },
      {
          "type": "function",
          "function": {
              "name": "bash",
              "description": "Run shell command",
              "parameters": {
                  "type": "object",
                  "properties": {"command": {"type": "string"}},
                  "required": ["command"],
              },
          },
      },
  ]


# ---------------------------------------------------------------------------
# 1. Config, Model Quirk Table, Effort Routing & Telemetry
# ---------------------------------------------------------------------------


def test_model_quirk_table_and_effort_routing() -> None:
  assert callable(serve.solve)

  neon = resolve_model_spec("google-cloud/gemini-4-neon")
  helium = resolve_model_spec("google-cloud/gemini-helium")
  opus = resolve_model_spec("google-cloud/claude-opus-5-5")
  gpt_oss = resolve_model_spec("google-cloud/gpt-oss-120b")
  gemma = resolve_model_spec("google-cloud/gemma-4-26b")

  assert neon.forbid_thinking_budget is True
  assert neon.preserve_thought_signature is True
  assert neon.default_effort == "xhigh"
  assert "max" not in neon.effort_levels

  assert helium.forbid_thinking_budget is True
  assert "minimal" in helium.effort_levels
  assert helium.default_effort == "xhigh"

  assert opus.uses_cache_control is True
  assert opus.preserve_thinking_blocks is True
  assert opus.forbid_vertex_claude_params is True
  assert opus.no_mid_convo_effort_change is True
  assert opus.default_effort == "max"

  assert gpt_oss.context_window == 131_072
  assert gpt_oss.default_compact_at == 90_000
  assert gemma.default_effort is None

  cfg = HarnessConfig.from_env({
      "MODEL_NAME": "gemini-helium",
      "MODEL_BASE_URL": "http://localhost:4000/v1",
      "MODEL_API_KEY": "test-proxy-token",
      "AEGIS_ENABLE_EFFORT_ROUTING": "1",
      "AEGIS_ENABLE_VERIFIER": "0",
      "AEGIS_ENABLE_MCP_BOOTSTRAP": "0",
      "AEGIS_ENABLE_ENG_TOOLS": "0",
  })
  assert cfg.enable_effort_routing is True
  assert cfg.enable_verifier is False
  assert cfg.enable_mcp_bootstrap is False
  assert cfg.enable_eng_tools is False
  assert select_effort(helium, "trivial", cfg) == "minimal"
  assert select_effort(helium, "intake", cfg) == "medium"
  assert select_effort(helium, "solve", cfg) == "high"
  assert select_effort(helium, "verify", cfg) == "xhigh"
  assert select_effort(neon, "trivial", cfg) == "low"
  assert select_effort(neon, "solve", cfg) == "high"
  assert select_effort(neon, "verify", cfg) == "xhigh"
  assert select_effort(opus, "solve", cfg) == "high"
  assert select_effort(opus, "verify", cfg) == "max"
  assert select_effort(gemma, "solve", cfg) is None

  # v2.0 + v2.1: full native 65,536 max_output_tokens, 260k Gemini compact_at,
  # and default max_fix_rounds=1 for Pareto cost efficiency
  assert cfg.max_output_tokens == 65_536
  assert cfg.compact_at_tokens == 260_000
  assert cfg.max_fix_rounds == 1
  cfg_neon = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon"})
  assert cfg_neon.max_output_tokens == 65_536
  assert cfg_neon.compact_at_tokens == 260_000
  assert cfg_neon.max_fix_rounds == 1
  assert resolve_model_spec("gemini-4-custom-preview").default_compact_at == 260_000
  assert resolve_model_spec("gemini-3.8-flash").default_compact_at == 260_000
  cfg_opus = HarnessConfig.from_env(
      {"MODEL_NAME": "claude-opus-5-5", "AEGIS_MAX_FIX_ROUNDS": "2"}
  )
  assert cfg_opus.max_output_tokens == 32_000
  assert cfg_opus.compact_at_tokens == 160_000
  assert cfg_opus.max_fix_rounds == 2

  # v2.1 + v2.2 + v2.6 prompt protocol guards (traceability, exact demands vs capacity margin,
  # 0.1 mm clash / 2-5 mm clearance gap & zero 0.000 mm coplanar contact, zero cosmetic-polish
  # verifier rejections, and 4 atomic constraint-register rules)
  assert "Document-to-Register" in INTAKE_SYSTEM_PROMPT
  assert "2–5 mm" in WORKER_SYSTEM_PROMPT and "0.000 mm" in WORKER_SYSTEM_PROMPT and "DCR <=" in WORKER_SYSTEM_PROMPT
  assert "0.1 mm" in VERIFIER_SYSTEM_PROMPT and "2–5 mm" in VERIFIER_SYSTEM_PROMPT and "0.000 mm" in VERIFIER_SYSTEM_PROMPT
  assert "NEVER reject or trigger a fix round solely for cosmetic" in VERIFIER_SYSTEM_PROMPT
  for prompt in (INTAKE_SYSTEM_PROMPT, WORKER_SYSTEM_PROMPT, VERIFIER_SYSTEM_PROMPT):
    p_low = prompt.lower()
    assert "one atomic numeric limit per row" in p_low
    assert "literal printed code coefficients" in p_low
    assert "per-document clause attribution" in p_low
    assert "primary member" in p_low and "capacit" in p_low
  for prompt in (WORKER_SYSTEM_PROMPT, VERIFIER_SYSTEM_PROMPT):
    p_low = prompt.lower()
    assert "row-cap triage" in p_low
    assert "groundwater/buoyancy/submerged-unit-weight" in p_low
    assert "design_basis.md" in p_low

  # v2.0: step_down_effort ladder on Gemini vs no-mid-convo-change on Claude
  assert step_down_effort(neon, "xhigh") == "high"
  assert step_down_effort(neon, "high") == "medium"
  assert step_down_effort(neon, "medium") == "low"
  assert step_down_effort(neon, "low") is None
  assert step_down_effort(helium, "low") == "minimal"
  assert step_down_effort(opus, "max") is None
  assert MAX_VERIFIER_TURNS == 10

  # Override "max" on Gemini coerces safely to "xhigh"
  cfg_override = HarnessConfig.from_env(
      {"MODEL_NAME": "gemini-4-neon", "REASONING_EFFORT": "max"}
  )
  assert select_effort(neon, "solve", cfg_override) == "xhigh"

  # Telemetry cost estimation
  tel = TokenTelemetry(neon)
  tel.record(
      "solve",
      input_tokens=1_000_000,
      output_tokens=100_000,
      cache_read_tokens=800_000,
  )
  # uncached 0.2M * $3 = $0.60, cached 0.8M * $0.15 = $0.12, out 0.1M * $15 = $1.50
  assert abs(tel.estimated_cost_usd() - 2.22) < 1e-6


# ---------------------------------------------------------------------------
# 2. LLM Request Formatting & Provider Quirks
# ---------------------------------------------------------------------------


def test_gemini_4_neon_and_helium_never_send_thinking_budget_and_preserve_thought_sig() -> None:
  for model_id in ("google-cloud/gemini-4-neon", "google-cloud/gemini-helium"):
    spec = resolve_model_spec(model_id)
    messages = [
        {"role": "system", "content": "You are an engineer."},
        {"role": "user", "content": "Check beam."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "extra_content": {"google": {"thought_signature": "sig_abc123"}},
                "function": {
                    "name": "read_file",
                    "arguments": '{"path": "a.txt"}',
                },
            }],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
    ]
    payload = build_openai_payload(
        messages=messages,
        tools=_sample_tools(),
        spec=spec,
        model_name=model_id,
        max_output_tokens=16_000,
        effort="xhigh",
        tool_choice="auto",
        extra_params={
            "thinkingBudget": 4096,
            "thinking_budget": 4096,
            "thinkingConfig": {"thinkingBudget": 0, "thinkingLevel": "HIGH"},
        },
    )
    assert "thinkingBudget" not in payload
    assert "thinking_budget" not in payload
    assert "thinkingBudget" not in payload.get("thinkingConfig", {})
    assert payload["reasoning_effort"] == "xhigh"
    assert (
        payload["messages"][2]["tool_calls"][0]["extra_content"]["google"][
            "thought_signature"
        ]
        == "sig_abc123"
    )
    assert _count_cache_controls(payload) == 0


def test_claude_opus_5_5_quirks_cache_control_and_forbidden_params() -> None:
  spec = resolve_model_spec("google-cloud/claude-opus-5-5")
  messages = [
      {"role": "system", "content": "System prompt"},
      {"role": "user", "content": "Task 1"},
      {
          "role": "assistant",
          "content": "Let me check",
          "thinking_blocks": [{
              "type": "thinking",
              "thinking": "deep thought",
              "signature": "sig_valid",
          }],
      },
      {"role": "user", "content": "Follow up"},
      {"role": "assistant", "content": "Working"},
      {"role": "user", "content": "Latest message"},
  ]
  orig_snapshot = json.dumps(messages)
  payload = build_openai_payload(
      messages=messages,
      tools=_sample_tools(),
      spec=spec,
      model_name="claude-opus-5-5",
      max_output_tokens=32_000,
      effort="max",
      tool_choice="required",  # forbidden on Vertex Claude -> coerced to "auto"
      extra_params={
          "temperature": 0.2,
          "top_p": 0.9,
          "top_k": 40,
          "budget_tokens": 10000,
          "thinking": {"type": "disabled"},
      },
  )
  assert json.dumps(messages) == orig_snapshot
  for bad in ("temperature", "top_p", "top_k", "budget_tokens", "thinking"):
    assert bad not in payload
  assert payload["tool_choice"] == "auto"
  assert "strict" not in payload["tools"][0]["function"]
  cc_count = _count_cache_controls(payload)
  assert 2 <= cc_count <= 4
  assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral"}
  assert payload["messages"][0]["content"][0]["cache_control"] == {
      "type": "ephemeral"
  }
  assert payload["messages"][-1]["content"][0]["cache_control"] == {
      "type": "ephemeral"
  }


def test_reply_merges_claude_thinking_blocks_and_gemini_extra_content() -> None:
  reply = Reply()
  reply.add_delta({
      "thinking_blocks": [{"type": "thinking", "thinking": "step 1. "}],
      "tool_calls": [{
          "index": 0,
          "id": "call_g1",
          "extra_content": {"google": {"thought_signature": "TSIG_999"}},
          "function": {"name": "read_file", "arguments": '{"pa'},
      }],
  })
  reply.add_delta({
      "thinking_blocks": [
          {
              "type": "thinking",
              "thinking": "step 2.",
              "signature": "CLAUDE_SIG_1",
          },
          {"type": "thinking", "thinking": "unsigned trailing thought"},
      ],
      "tool_calls": [{
          "index": 0,
          "function": {"arguments": 'th": "spec.pdf"}'},
      }],
  })
  reply.finalize_calls(1)
  msg = reply.to_message()
  assert len(msg["thinking_blocks"]) == 1
  assert msg["thinking_blocks"][0]["thinking"] == "step 1. step 2."
  assert msg["thinking_blocks"][0]["signature"] == "CLAUDE_SIG_1"
  assert (
      msg["tool_calls"][0]["extra_content"]["google"]["thought_signature"]
      == "TSIG_999"
  )
  assert parse_tool_arguments(reply.calls[0]) == {"path": "spec.pdf"}


def test_multimodal_tool_result_translation_openai_and_anthropic() -> None:
  png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
  img = ImageBlock(data_b64=png_b64, mime_type="image/png", label="sheet A101")
  res1 = ToolResult(text="Rendered page 1", images=[img])
  res2 = ToolResult(text="Read schedule text")

  oai_msgs: list[dict[str, Any]] = [
      {"role": "system", "content": "sys"},
      {"role": "user", "content": "inspect"},
      {
          "role": "assistant",
          "content": None,
          "tool_calls": [
              {
                  "id": "c1",
                  "type": "function",
                  "function": {"name": "render_pdf_page", "arguments": "{}"},
              },
              {
                  "id": "c2",
                  "type": "function",
                  "function": {"name": "read_file", "arguments": "{}"},
              },
          ],
      },
  ]
  append_tool_results(oai_msgs, [("c1", res1), ("c2", res2)], api_style="openai")
  assert oai_msgs[3]["role"] == "tool" and oai_msgs[3]["tool_call_id"] == "c1"
  assert oai_msgs[4]["role"] == "tool" and oai_msgs[4]["tool_call_id"] == "c2"
  assert oai_msgs[5]["role"] == "user" and oai_msgs[5]["_aegis_visual"] is True
  assert oai_msgs[5]["content"][1]["image_url"]["url"].startswith(
      "data:image/png;base64,"
  )
  wire_oai = build_openai_payload(
      messages=oai_msgs,
      tools=_sample_tools(),
      spec=resolve_model_spec("gemini-4-neon"),
      model_name="gemini-4-neon",
      max_output_tokens=4096,
  )
  assert "_aegis_visual" not in wire_oai["messages"][5]

  anth_msgs = oai_msgs[:3]
  append_tool_results(
      anth_msgs, [("c1", res1), ("c2", res2)], api_style="anthropic"
  )
  wire_anth = build_anthropic_payload(
      messages=anth_msgs,
      tools=_sample_tools(),
      spec=resolve_model_spec("claude-opus-5-5"),
      model_name="claude-opus-5-5",
      max_output_tokens=4096,
      effort="max",
      tool_choice="required",
  )
  assert wire_anth["tool_choice"] == {"type": "auto"}
  assert wire_anth["output_config"] == {"effort": "max"}
  assert _count_cache_controls(wire_anth) <= 4
  tool_user_turn = wire_anth["messages"][-1]
  assert tool_user_turn["role"] == "user"
  first_tr = tool_user_turn["content"][0]
  assert first_tr["type"] == "tool_result"
  assert any(
      b.get("type") == "image" and b["source"]["data"] == png_b64
      for b in first_tr["content"]
  )


# ---------------------------------------------------------------------------
# 3. Streaming SSE, Retry (429 / Dropped Stream), 400 Remedy & Usage Frames
# ---------------------------------------------------------------------------


def test_llm_streaming_retries_dropped_stream_and_reports_usage() -> None:
  async def _run() -> None:
    attempts = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
      attempts["n"] += 1
      if attempts["n"] == 1:
        return httpx.Response(429, text="rate limited")
      if attempts["n"] == 2:
        partial_sse = (
            'data: {"choices":[{"delta":{"content":"GARBAGE_PARTIAL"},'
            '"finish_reason":null}]}\n\n'
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=partial_sse.encode(),
        )
      good_sse = (
          'data: {"choices":[{"delta":{"content":"Verified "},"finish_reason":null}]}\n\n'
          'data: {"choices":[{"delta":{"content":"answer."},"finish_reason":"stop"}]}\n\n'
          'data: {"choices":[],"usage":{"prompt_tokens":1200,"completion_tokens":45,'
          '"prompt_tokens_details":{"cached_tokens":900}}}\n\n'
          "data: [DONE]\n\n"
      )
      return httpx.Response(
          200,
          headers={"content-type": "text/event-stream"},
          content=good_sse.encode(),
      )

    cfg = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock.local/v1",
        "MODEL_API_KEY": "test-proxy-token",
    })
    session = FakeSession()
    client = LLMClient(
        cfg,
        transport=httpx.MockTransport(handler),
        retry_waits=(0.01, 0.01, 0.01),
    )
    try:
      reply = await client.complete(
          messages=[{"role": "user", "content": "hi"}],
          tools=None,
          session=session,
          phase="solve",
          effort="xhigh",
      )
    finally:
      await client.aclose()

    assert attempts["n"] == 3
    assert reply.text == "Verified answer."
    assert session.usages == [("gemini-4-neon", 1200, 45, 900)]

  asyncio.run(_run())


def test_llm_400_remedy_switches_max_tokens_and_drops_effort() -> None:
  async def _run() -> None:
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
      body = json.loads(request.content.decode())
      seen_payloads.append(body)
      if "max_completion_tokens" in body:
        return httpx.Response(
            400, text="Unsupported parameter: max_completion_tokens"
        )
      if "reasoning_effort" in body:
        return httpx.Response(400, text="Unknown parameter: reasoning_effort")
      sse = (
          'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],'
          '"usage":{"prompt_tokens":50,"completion_tokens":5}}\n\n'
      )
      return httpx.Response(
          200,
          headers={"content-type": "text/event-stream"},
          content=sse.encode(),
      )

    cfg = HarnessConfig.from_env({
        "MODEL_NAME": "gpt-oss-120b",
        "MODEL_BASE_URL": "http://mock.local/v1",
        "MODEL_API_KEY": "test-proxy-token",
    })
    client = LLMClient(
        cfg,
        transport=httpx.MockTransport(handler),
        retry_waits=(0.01,),
    )
    try:
      reply = await client.complete(
          messages=[{"role": "user", "content": "hi"}],
          tools=None,
          session=FakeSession(),
          effort="high",
      )
    finally:
      await client.aclose()

    assert reply.text == "ok"
    assert len(seen_payloads) == 3
    assert "max_tokens" in seen_payloads[-1]
    assert "reasoning_effort" not in seen_payloads[-1]

  asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Hybrid MCP Mode Switching + Phase-0 Discovery + 401 Auth Recovery
# ---------------------------------------------------------------------------


def test_mcp_hybrid_direct_vs_catalog_and_sse_session_reuse() -> None:
  async def _run() -> None:
    seen_headers: list[dict[str, str]] = []

    def make_http_handler(tool_count: int, auth_fail_tool: str | None = None):
      async def http_handler(url, method, headers, body, timeout_sec):
        seen_headers.append(dict(headers))
        req = json.loads(body.decode())
        m = req["method"]
        rid = req.get("id")
        if m == "initialize":
          resp_body = json.dumps({
              "jsonrpc": "2.0",
              "id": rid,
              "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
          })
          sse = f"event: message\ndata: {resp_body}\n\n".encode()
          return {
              "status": 200,
              "headers": {
                  "Content-Type": "text/event-stream",
                  "Mcp-Session-Id": "plebench-session-42",
              },
              "body": sse,
              "truncated": False,
          }
        if m == "notifications/initialized":
          return {"status": 202, "headers": {}, "body": b"", "truncated": False}
        if m == "tools/list":
          tools = [
              {
                  "name": "list_projects" if i == 0 else f"tool_{i}",
                  "description": f"Tool number {i} for engineering world app",
                  "inputSchema": {"type": "object", "properties": {}},
              }
              for i in range(tool_count)
          ]
          if auth_fail_tool:
            tools.append({
                "name": auth_fail_tool,
                "description": "Protected inbox listing",
                "inputSchema": {"type": "object", "properties": {}},
            })
          return {
              "status": 200,
              "headers": {"Content-Type": "application/json"},
              "body": json.dumps(
                  {"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}}
              ).encode(),
              "truncated": False,
          }
        if m == "tools/call":
          tname = req["params"]["name"]
          if tname == auth_fail_tool:
            return {
                "status": 401,
                "headers": {"Content-Type": "text/plain"},
                "body": b"401 Unauthenticated: API key rejected",
                "truncated": False,
            }
          return {
              "status": 200,
              "headers": {"Content-Type": "application/json"},
              "body": json.dumps({
                  "jsonrpc": "2.0",
                  "id": rid,
                  "result": {
                      "content": [{"type": "text", "text": f"OK:{tname}"}]
                  },
              }).encode(),
              "truncated": False,
          }
        raise AssertionError(f"unexpected MCP method {m}")

      return http_handler

    # Case A: Small server (<=64 tools & <=25KB) -> direct mode + Phase-0 401 recovery
    sess_small = FakeSession(
        mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:8000/mcp/"}]
    )
    sess_small.http_handler = make_http_handler(3, auth_fail_tool="list_emails")
    mgr_small = MCPManager(
        sess_small, direct_max_tools=64, direct_max_bytes=25_000
    )
    await mgr_small.connect_all()
    assert mgr_small.mode == "direct"
    assert any(
        t["function"]["name"] == "apps__list_projects"
        for t in mgr_small.get_tool_definitions()
    )
    assert seen_headers[2].get("Mcp-Session-Id") == "plebench-session-42"
    assert seen_headers[2].get("MCP-Protocol-Version") == "2025-06-18"

    report = await mgr_small.run_world_discovery(enabled=True, is_trivial=False)
    assert "OK:list_projects" in report
    assert "Auth Warnings" in report
    assert "401" in report

    # Case B: Large server (80 tools > 64) -> catalog mode (`mcp_find`, `mcp_call`)
    sess_big = FakeSession(
        mcp_servers=[{"name": "world", "url": "http://127.0.0.1:8000/mcp/"}]
    )
    sess_big.http_handler = make_http_handler(80)
    mgr_big = MCPManager(sess_big, direct_max_tools=64, direct_max_bytes=25_000)
    await mgr_big.connect_all()
    assert mgr_big.mode == "catalog"
    names = [t["function"]["name"] for t in mgr_big.get_tool_definitions()]
    assert names == ["mcp_find", "mcp_call"]
    assert "world__list_projects" in mgr_big.find_tools("list_projects")
    out_text, _imgs, is_err = await mgr_big.execute_mcp_tool(
        "mcp_call", {"name": "world__list_projects", "arguments": {}}
    )
    assert not is_err and out_text == "OK:list_projects"

  asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Two-Stage Proactive Compaction & Emergency Fallback
# ---------------------------------------------------------------------------


def test_two_stage_compaction_preserves_ledger_and_recent_turns() -> None:
  async def _run() -> None:
    ledger = ConstraintLedger(
        raw_plan="Deliver /app/output/submission.zip; G-gate: drift <= 4.0 in."
    )
    cm = ContextManager(
        compact_at_tokens=500,
        keep_recent_results=2,
        keep_recent_visuals=1,
        ledger=ledger,
    )
    big_out = "X" * 3000
    png_b64 = base64.b64encode(b"fake_png").decode()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Solve structural task"},
    ]
    for i in range(6):
      messages.append({
          "role": "assistant",
          "content": f"Step {i}",
          "thinking_blocks": [
              {"type": "thinking", "thinking": f"t{i}", "signature": f"s{i}"}
          ],
          "tool_calls": [{
              "id": f"c{i}",
              "type": "function",
              "function": {"name": "read_file", "arguments": "{}"},
          }],
      })
      messages.append({
          "role": "tool",
          "tool_call_id": f"c{i}",
          "content": f"step{i}:" + big_out,
      })
      if i in (0, 5):
        messages.append({
            "role": "user",
            "_aegis_visual": True,
            "content": [
                {"type": "text", "text": f"[Visual inspection: page {i}]"},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{png_b64}"},
                },
            ],
        })

    did_s1, trimmed = cm.stage1_trim(messages, force=False)
    assert did_s1 and trimmed >= 4
    assert "trimmed to save context" in messages[3]["content"]
    assert "pruned to save context" in messages[4]["content"]
    assert big_out in messages[-2]["content"]
    assert isinstance(messages[-1]["content"], list)

    def summary_handler(_req: httpx.Request) -> httpx.Response:
      sse = (
          'data: {"choices":[{"delta":{"content":"Verified drift=3.2 in; wrote v1."},'
          '"finish_reason":"stop"}],"usage":{"prompt_tokens":400,"completion_tokens":30}}\n\n'
      )
      return httpx.Response(
          200,
          headers={"content-type": "text/event-stream"},
          content=sse.encode(),
      )

    cfg = HarnessConfig.from_env(
        {"MODEL_NAME": "claude-opus-5-5", "MODEL_BASE_URL": "http://mock.local/v1"}
    )
    llm = LLMClient(cfg, transport=httpx.MockTransport(summary_handler))
    try:
      did_s2, replaced = await cm.stage2_summarize(messages, llm, FakeSession())
    finally:
      await llm.aclose()

    assert did_s2 and replaced > 0
    assert messages[1]["_aegis_compacted"] is True
    assert "Solve structural task" in messages[1]["content"]
    assert "Verified drift=3.2 in" in messages[1]["content"]
    assert "G-gate: drift <= 4.0 in." in messages[1]["content"]
    # Kept turn immediately after merged user message must be assistant (zero consecutive user turns!)
    assert messages[2]["role"] == "assistant"
    assert not any(
        messages[i]["role"] == "user" and messages[i + 1]["role"] == "user"
        for i in range(len(messages) - 1)
    )

    assert (
        cm.emergency_cut_unread(
            messages, context_window=2000, output_ceiling=512
        )
        is True
    )
    assert len(messages[-2]["content"]) < len(big_out)

    # Error-path regression: stage2_summarize must catch asyncio.TimeoutError without NameError
    class _TimeoutLLM:
      async def complete(self, **_kwargs: Any) -> Any:
        raise asyncio.TimeoutError("simulated timeout")

    long_msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
    ] + [
        {"role": "assistant" if i % 2 == 0 else "user", "content": f"m{i}"}
        for i in range(12)
    ]
    ok, rep = await cm.stage2_summarize(long_msgs, _TimeoutLLM(), FakeSession())  # type: ignore[arg-type]
    assert ok is False and rep == 0

  asyncio.run(_run())


def test_anthropic_usage_sums_cache_tokens_and_mutating_verb_boundaries() -> None:
  # Anthropic usage regression: input_tokens excludes cache_read + cache_creation
  r = Reply()
  r.update_usage({
      "input_tokens": 200,
      "cache_read_input_tokens": 800,
      "cache_creation_input_tokens": 100,
      "output_tokens": 50,
  })
  assert r.input_tokens == 1100
  assert r.cache_read_tokens == 800
  assert r.output_tokens == 50
  tel = TokenTelemetry(resolve_model_spec("claude-opus-5-5"))
  tel.record("solve", r.input_tokens, r.output_tokens, r.cache_read_tokens)
  assert tel.total.input_tokens == 1100
  assert tel.total.cache_read_tokens == 800

  # Token-boundary mutating MCP verb check
  for benign in (
      "apps__get_settings",
      "apps__list_posts",
      "apps__get_address",
      "apps__get_dataset",
      "apps__get_input",
      "apps__read_output",
  ):
    assert is_mutating_tool_name(benign) is False, f"false positive on {benign}"
  for mutating in (
      "apps__create_work_package",
      "apps__updateIssue",
      "apps__post_comment",
      "apps__delete_file",
      "apps__set_status",
      "apps__add_comment",
  ):
    assert is_mutating_tool_name(mutating) is True, f"missed mutating {mutating}"


# ---------------------------------------------------------------------------
# 6. Orchestrator: Trivial Fast-Path, 4-Phase Workflow & Clean Cancel (<10s)
# ---------------------------------------------------------------------------


def test_trivial_task_detection() -> None:
  assert is_trivial_task("Create a file named `hello.txt` in `/app` whose content is HELLO. Reply done.", 0) is True
  assert is_trivial_task("The task's MCP server `apps` has a tool named `secret_word`. Call it and create `mcp.txt`.", 0) is True
  assert is_trivial_task("Create /app/hello.txt with HELLO", 10) is False  # >5 workspace files
  assert is_trivial_task("Inspect floor.dxf and summarize", 1) is False
  assert is_trivial_task("Follow instructions in task.md", 1) is False
  assert _is_pass_verdict("") is False
  assert _is_pass_verdict("   ") is False
  assert _is_pass_verdict("PASS") is True
  assert _is_pass_verdict("**PASS.**") is True
  assert _is_pass_verdict("[CRITICAL G-GATE] Missing file") is False


def test_cross_provider_regressions_threshold_413_mcp_and_stream_call_idx() -> None:
  # 1. Gemini 1M context window must NOT inflate 180k compact_at to 262k
  cm = ContextManager(compact_at_tokens=180_000)
  assert cm.compact_threshold(1_048_576, 32_000) == 180_000

  # 2. Image byte budget prunes oldest images over cap
  big_b64 = "A" * 1000
  img_msgs: list[dict[str, Any]] = [
      {"role": "system", "content": "s"},
      {"role": "assistant", "content": "a"},
      {
          "role": "user",
          "_aegis_visual": True,
          "content": [
              {"type": "text", "text": "[Visual inspection: old]"},
              {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{big_b64}"}},
          ],
      },
      {"role": "assistant", "content": "a2"},
      {
          "role": "user",
          "_aegis_visual": True,
          "content": [
              {"type": "text", "text": "[Visual inspection: new]"},
              {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{big_b64}"}},
          ],
      },
  ]
  assert cm.enforce_image_byte_budget(img_msgs, max_b64_bytes=1200) == 1
  assert isinstance(img_msgs[2]["content"], str)
  assert isinstance(img_msgs[4]["content"], list)

  # 3. Nested extra_body thinking_budget stripped on Gemini 4
  p = build_openai_payload(
      messages=[{"role": "user", "content": "hi"}],
      tools=None,
      spec=resolve_model_spec("gemini-4-neon"),
      model_name="gemini-4-neon",
      max_output_tokens=4096,
      extra_params={"extra_body": {"google": {"thinking_config": {"thinking_budget": 1024}}}},
  )
  assert "thinking_budget" not in p["extra_body"]["google"]["thinking_config"]

  # 4. Parallel tool calls with colliding index allocate distinct keys
  r = Reply()
  r.add_call_delta({"index": 0, "id": "id_a", "function": {"name": "read_file", "arguments": "{}"}})
  r.add_call_delta({"index": 0, "id": "id_b", "function": {"name": "bash", "arguments": "{}"}})
  assert len(r.calls) == 2
  assert {c["id"] for c in r.calls.values()} == {"id_a", "id_b"}

  # 5. MCP structuredContent, annotations.readOnlyHint, and SVG rejection
  text, imgs, is_err = _format_mcp_result(
      {"content": [], "structuredContent": {"queue_id": 42, "status": "approved"}}
  )
  assert not is_err and '"queue_id": 42' in text and imgs == []
  svg_text, svg_imgs, _ = _format_mcp_result(
      {"content": [{"type": "image", "mimeType": "image/svg+xml", "data": "PHN2Zz4="}]}
  )
  assert "omitted" in svg_text and svg_imgs == []
  assert is_tool_read_only({"name": "create_view", "annotations": {"readOnlyHint": True}}) is True
  assert is_tool_read_only({"name": "get_state", "annotations": {"readOnlyHint": False}}) is False

  # 6. HTTP 413 routes into on_context_full remedy
  async def _test_413() -> None:
    calls = {"n": 0, "compacted": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
      calls["n"] += 1
      if calls["n"] == 1:
        return httpx.Response(413, text="payload too large")
      sse = (
          'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}],'
          '"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n'
          "data: [DONE]\n\n"
      )
      return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    async def on_full(_err: str) -> bool:
      calls["compacted"] += 1
      return True

    cfg = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon", "MODEL_BASE_URL": "http://mock.local/v1"})
    llm = LLMClient(cfg, transport=httpx.MockTransport(handler))
    try:
      rep = await llm.complete(
          messages=[{"role": "user", "content": "hi"}],
          tools=None,
          session=FakeSession(),
          on_context_full=on_full,
      )
    finally:
      await llm.aclose()
    assert rep.text == "recovered" and calls["compacted"] == 1

  asyncio.run(_test_413())


def test_orchestrator_four_phase_intake_worker_verifier_fix_flow() -> None:
  async def _run() -> None:
    turn_scripts = [
        {
            "content": (
                "## Plan\n- Deliverable: /app/report.txt\n"
                "- G-gate: include VERIFIED_OK"
            )
        },
        {
            "tool_calls": [{
                "id": "w1",
                "name": "write_file",
                "arguments": json.dumps(
                    {"path": "/app/report.txt", "content": "DRAFT"}
                ),
            }]
        },
        {"content": "Wrote /app/report.txt with draft calculation."},
        {
            "content": (
                "[CRITICAL G-GATE] /app/report.txt is missing VERIFIED_OK."
            )
        },
        {
            "tool_calls": [{
                "id": "w2",
                "name": "write_file",
                "arguments": json.dumps(
                    {"path": "/app/report.txt", "content": "VERIFIED_OK"}
                ),
            }]
        },
        {"content": "Updated /app/report.txt with VERIFIED_OK."},
        {"content": "PASS"},
    ]
    seen_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
      req_json = json.loads(request.content.decode())
      seen_requests.append(req_json)
      script = turn_scripts.pop(0)
      if "tool_calls" in script:
        delta = {
            "tool_calls": [
                {
                    "index": idx,
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": tc["arguments"],
                    },
                }
                for idx, tc in enumerate(script["tool_calls"])
            ]
        }
        finish = "tool_calls"
      else:
        delta = {"content": script["content"]}
        finish = "stop"
      sse = (
          f"data: {json.dumps({'choices': [{'delta': delta, 'finish_reason': finish}], 'usage': {'prompt_tokens': 100, 'completion_tokens': 20}})}\n\n"
          "data: [DONE]\n\n"
      )
      return httpx.Response(
          200,
          headers={"content-type": "text/event-stream"},
          content=sse.encode(),
      )

    cfg = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock.local/v1",
        "MODEL_API_KEY": "test-proxy-token",
        "AEGIS_ENABLE_VERIFIER": "1",
        "AEGIS_ENABLE_EFFORT_ROUTING": "1",
        "AEGIS_MAX_FIX_ROUNDS": "2",
    })
    session = FakeSession(
        instruction=(
            "Design structural steel diaphragm and deliver /app/report.txt "
            "satisfying ASCE 7-22 hard G-gate requirements. "
            + ("engineering specification details " * 20)
        ),
        time_left_sec=3600.0,
    )
    llm = LLMClient(cfg, transport=httpx.MockTransport(handler))
    orch = AegisOrchestrator(session, cfg, llm=llm)
    final = await orch.run()
    await llm.aclose()

    assert "VERIFIED_OK" in final
    assert session.files["/app/report.txt"] == b"VERIFIED_OK"
    assert len(seen_requests) == 7
    intake_tools = {t["function"]["name"] for t in seen_requests[0]["tools"]}
    assert "write_file" not in intake_tools
    assert seen_requests[0]["reasoning_effort"] == "medium"
    worker_tools = {t["function"]["name"] for t in seen_requests[1]["tools"]}
    assert "write_file" in worker_tools
    assert seen_requests[1]["reasoning_effort"] == "high"
    verifier_req = seen_requests[3]
    assert len(verifier_req["messages"]) == 2
    assert verifier_req["reasoning_effort"] == "xhigh"
    verifier_tools = {t["function"]["name"] for t in verifier_req["tools"]}
    assert "write_file" not in verifier_tools

  asyncio.run(_run())


def test_v21_default_single_fix_round_stops_before_verifier_r2() -> None:
  """Verifies v2.1 default `max_fix_rounds=1` runs Verifier R1 + Fix R1 and skips R2."""

  async def _run() -> None:
    turn_scripts = [
        {"content": "Plan: write /app/report.txt"},
        {
            "tool_calls": [{
                "id": "w1",
                "name": "write_file",
                "arguments": json.dumps({"path": "/app/report.txt", "content": "V1"}),
            }]
        },
        {"content": "Wrote V1."},
        {"content": "[CRITICAL G-GATE] Update /app/report.txt to V2."},
        {
            "tool_calls": [{
                "id": "w2",
                "name": "write_file",
                "arguments": json.dumps({"path": "/app/report.txt", "content": "V2"}),
            }]
        },
        {"content": "Fixed /app/report.txt to V2."},
    ]
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
      calls["n"] += 1
      script = turn_scripts.pop(0)
      if "tool_calls" in script:
        delta = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]},
                }
                for tc in script["tool_calls"]
            ]
        }
        finish = "tool_calls"
      else:
        delta = {"content": script["content"]}
        finish = "stop"
      sse = (
          f"data: {json.dumps({'choices': [{'delta': delta, 'finish_reason': finish}], 'usage': {'prompt_tokens': 100, 'completion_tokens': 10}})}\n\n"
          "data: [DONE]\n\n"
      )
      return httpx.Response(
          200, headers={"content-type": "text/event-stream"}, content=sse.encode()
      )

    cfg = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock.local/v1",
        "MODEL_API_KEY": "test-proxy-token",
    })
    assert cfg.max_fix_rounds == 1
    session = FakeSession(
        instruction="Design roof diaphragm and write /app/report.txt " + ("details " * 40),
        time_left_sec=3600.0,
    )
    llm = LLMClient(cfg, transport=httpx.MockTransport(handler))
    orch = AegisOrchestrator(session, cfg, llm=llm)
    final = await orch.run()
    await llm.aclose()

    assert calls["n"] == 6  # Intake + Solve(2) + Verify R1 + Fix R1(2), NO Verify R2!
    assert session.files["/app/report.txt"] == b"V2"
    assert "V2" in final

  asyncio.run(_run())


def test_v2_thinking_length_recovery_checkpoint_and_deliverable_guard() -> None:
  """Verifies v2.0 thinking-only length recovery, early checkpoint & deliverable guard."""

  async def _run() -> None:
    # 1. Early checkpoint triggers at min(35m, 25% total) OR turn 40 (NOT 151 min on 6h!)
    cfg = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock.local/v1",
        "MODEL_API_KEY": "test-proxy-token",
        "AEGIS_ENABLE_VERIFIER": "0",
        "AEGIS_ENABLE_EFFORT_ROUTING": "1",
    })
    sess_6h = FakeSession(
        instruction="Cooling water flush plan " + ("spec " * 100),
        time_left_sec=21_600.0,  # 6 hours
    )
    orch_6h = AegisOrchestrator(sess_6h, cfg)
    try:
      assert orch_6h._should_trigger_checkpoint(turns=5, left=21_600.0 - 1800.0) is False  # 30m < 35m
      assert orch_6h._should_trigger_checkpoint(turns=5, left=21_600.0 - 2100.0) is True   # 35m >= 35m
      assert orch_6h._should_trigger_checkpoint(turns=40, left=21_500.0) is True           # turn 40
    finally:
      await orch_6h.llm.aclose()

    # 2. Thinking-only length exhaustion steps down effort, prunes >2 MiB image,
    #    and deliverable guard prevents exiting Solve with 0 files written!
    huge_b64 = "B" * (2_500_000)
    seen_efforts: list[str] = []
    turn_idx = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
      body = json.loads(request.content.decode())
      seen_efforts.append(body.get("reasoning_effort", ""))
      turn_idx["n"] += 1
      n = turn_idx["n"]
      if n == 1:
        # Phase 1 Intake
        delta, finish = {"content": "Plan: write /app/output.txt"}, "stop"
      elif n == 2:
        # Phase 2 Solve turn 1: thinking-only length exhaustion (empty text, no tool calls!)
        delta, finish = {"content": ""}, "length"
      elif n == 3:
        # Phase 2 Solve turn 2 (after effort stepdown high -> medium): tries to exit with 0 files written!
        delta, finish = {"content": "I am done without writing files."}, "stop"
      elif n == 4:
        # Phase 2 Solve turn 3 (after Deliverable Guard blocked premature exit): writes deliverable!
        delta = {
            "tool_calls": [{
                "index": 0,
                "id": "call_fix",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps(
                        {"path": "/app/output.txt", "content": "COMPLETE_V1"}
                    ),
                },
            }]
        }
        finish = "tool_calls"
      else:
        delta, finish = {"content": "Delivered /app/output.txt successfully."}, "stop"

      sse = (
          f"data: {json.dumps({'choices': [{'delta': delta, 'finish_reason': finish}], 'usage': {'prompt_tokens': 100, 'completion_tokens': 20}})}\n\n"
          "data: [DONE]\n\n"
      )
      return httpx.Response(
          200, headers={"content-type": "text/event-stream"}, content=sse.encode()
      )

    session = FakeSession(
        instruction="Design cooling water flush plan and write /app/output.txt " + ("details " * 40),
        time_left_sec=3600.0,
    )
    llm = LLMClient(cfg, transport=httpx.MockTransport(handler))
    orch = AegisOrchestrator(session, cfg, llm=llm)
    # Also verify >2 MiB image pruning works cleanly on thinking-only recovery
    test_msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        {
            "role": "user",
            "_aegis_visual": True,
            "content": [
                {"type": "text", "text": "[Visual inspection: huge]"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{huge_b64}"}},
            ],
        },
    ]
    assert orch.context.total_image_b64_bytes(test_msgs) > 2 * 1024 * 1024
    assert orch.context.enforce_image_byte_budget(test_msgs, max_b64_bytes=2 * 1024 * 1024) == 1
    assert orch.context.total_image_b64_bytes(test_msgs) == 0

    final = await orch.run()
    await llm.aclose()

    assert session.files.get("/app/output.txt") == b"COMPLETE_V1"
    assert "Delivered /app/output.txt" in final
    # Intake=medium, Solve turn 1=high (length exhaustion), Solve turn 2=medium (stepped down!),
    # Solve turn 3=medium (deliverable guard), Solve turn 4=medium (v3.0 3-turn step-down hold!)
    assert seen_efforts == ["medium", "high", "medium", "medium", "medium"]

  asyncio.run(_run())


def test_v23_claude_thinking_signature_stripping_on_trim_prune_and_400_remedy() -> None:
  """Verifies v2.3 Claude thinking_blocks binding fixes across stage1_trim, image prune & HTTP 400."""
  cm = ContextManager(compact_at_tokens=500, keep_recent_results=1, keep_recent_visuals=1)
  big_out = "D" * 2000

  # 1. stage1_trim: assistant BEFORE first mutated index keeps thinking_blocks;
  #    ALL assistants AFTER first mutated index have thinking_blocks stripped!
  msgs_trim: list[dict[str, Any]] = [
      {"role": "system", "content": "sys"},
      {"role": "user", "content": "task"},
      {
          "role": "assistant",
          "content": "step 0",
          "thinking_blocks": [{"type": "thinking", "thinking": "t0", "signature": "sig0"}],
          "tool_calls": [{"id": "c0", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
      },
      {"role": "tool", "tool_call_id": "c0", "content": "short ok"},
      {
          "role": "assistant",
          "content": "step 1",
          "thinking_blocks": [{"type": "thinking", "thinking": "t1", "signature": "sig1"}],
          "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
      },
      {"role": "tool", "tool_call_id": "c1", "content": big_out},
      {
          "role": "assistant",
          "content": "step 2",
          "thinking_blocks": [{"type": "thinking", "thinking": "t2", "signature": "sig2"}],
          "provider_specific_fields": {
              "thinking_blocks": [{"type": "thinking", "thinking": "t2", "signature": "sig2"}]
          },
          "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
      },
      {"role": "tool", "tool_call_id": "c2", "content": "latest"},
  ]
  did_s1, trimmed = cm.stage1_trim(msgs_trim, force=False)
  assert did_s1 and trimmed == 1
  assert "thinking_blocks" in msgs_trim[2]
  assert "thinking_blocks" in msgs_trim[4]
  assert "thinking_blocks" not in msgs_trim[6]
  assert "provider_specific_fields" not in msgs_trim[6]

  # 2. enforce_image_byte_budget: preserves prefix assistant thinking_blocks, strips downstream!
  big_b64 = "Z" * 1000
  msgs_img: list[dict[str, Any]] = [
      {"role": "system", "content": "sys"},
      {"role": "user", "content": "task"},
      {
          "role": "assistant",
          "content": "render 1",
          "thinking_blocks": [{"type": "thinking", "thinking": "a0", "signature": "sa0"}],
      },
      {
          "role": "user",
          "_aegis_visual": True,
          "content": [
              {"type": "text", "text": "[Visual inspection: old]"},
              {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{big_b64}"}},
          ],
      },
      {
          "role": "assistant",
          "content": "render 2",
          "thinking_blocks": [{"type": "thinking", "thinking": "a1", "signature": "sa1"}],
      },
      {
          "role": "user",
          "_aegis_visual": True,
          "content": [
              {"type": "text", "text": "[Visual inspection: new]"},
              {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{big_b64}"}},
          ],
      },
  ]
  assert cm.enforce_image_byte_budget(msgs_img, max_b64_bytes=1200) == 1
  assert "thinking_blocks" in msgs_img[2]
  assert "thinking_blocks" not in msgs_img[4]

  # 3. HTTP 400 Invalid signature in thinking block -> _remedy strips ALL thinking_blocks & retries!
  async def _test_400_sig() -> None:
    seen_payloads: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
      body = json.loads(req.content.decode())
      seen_payloads.append(body)
      if len(seen_payloads) == 1:
        return httpx.Response(
            400,
            text=(
                "Invalid `signature` in `thinking` block. The block is bound to a "
                "different conversation. Content before this block differs from "
                "when it was created, first at `messages.2.content.0`."
            ),
        )
      sse = (
          'data: {"choices":[{"delta":{"content":"recovered-opus"},"finish_reason":"stop"}],'
          '"usage":{"prompt_tokens":100,"completion_tokens":10}}\n\n'
          "data: [DONE]\n\n"
      )
      return httpx.Response(
          200, headers={"content-type": "text/event-stream"}, content=sse.encode()
      )

    cfg = HarnessConfig.from_env(
        {"MODEL_NAME": "claude-opus-5-5", "MODEL_BASE_URL": "http://mock.local/v1"}
    )
    history = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": "earlier",
            "thinking_blocks": [{"type": "thinking", "thinking": "old", "signature": "stale_sig"}],
        },
        {"role": "user", "content": "continue"},
    ]
    llm = LLMClient(cfg, transport=httpx.MockTransport(handler))
    try:
      rep = await llm.complete(
          messages=history,
          tools=None,
          session=FakeSession(),
          effort="high",
      )
    finally:
      await llm.aclose()

    assert rep.text == "recovered-opus"
    assert len(seen_payloads) == 2
    assert "thinking_blocks" in seen_payloads[0]["messages"][2]
    assert "thinking_blocks" not in seen_payloads[1]["messages"][2]
    assert "thinking_blocks" not in history[2]

  asyncio.run(_test_400_sig())


def test_v24_pareto_watchdog_turn_caps_token_budget_checkpoints_and_reconciliation() -> None:
  """Verifies v2.4 turn caps, soft/hard token watchdogs, compaction-proof checkpoints & verifier reconciliation."""
  # 1. Config defaults & Cross-File Reconciliation prompt guard
  cfg_def = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon"})
  assert cfg_def.max_solve_turns == 160
  assert cfg_def.max_fix_turns == 40
  assert cfg_def.solve_soft_input_tokens == 20_000_000
  assert cfg_def.solve_hard_input_tokens == 28_000_000
  assert "cross-reconcile" in VERIFIER_SYSTEM_PROMPT.lower()
  assert "legality tables" in VERIFIER_SYSTEM_PROMPT.lower()

  # 2. Compaction-proof 3 escalating checkpoints survive Stage-2 message replacement
  async def _test_checkpoints() -> None:
    sess = FakeSession(
        instruction="Complex takeoff task " + ("details " * 40),
        time_left_sec=21_600.0,
    )
    orch = AegisOrchestrator(sess, cfg_def)
    try:
      assert orch._next_checkpoint_nudge(turns=20, left=21_000.0, wrote_deliverable=False) is None
      cp1 = orch._next_checkpoint_nudge(turns=40, left=20_000.0, wrote_deliverable=False)
      assert cp1 is not None and cp1[0] == 1 and "1/3" in cp1[1]
      # Duplicate at turn 41 does not re-fire milestone 1
      assert orch._next_checkpoint_nudge(turns=41, left=19_900.0, wrote_deliverable=False) is None
      # Simulate Stage-2 compaction wiping messages — orchestrator state preserves milestone 1 and fires 2 & 3!
      cp2 = orch._next_checkpoint_nudge(turns=85, left=19_000.0, wrote_deliverable=False)
      assert cp2 is not None and cp2[0] == 2 and "2/3" in cp2[1]
      cp3 = orch._next_checkpoint_nudge(turns=125, left=18_000.0, wrote_deliverable=True)
      assert cp3 is not None and cp3[0] == 3 and "3/3" in cp3[1]
      assert orch._checkpoint_milestones_fired == {1, 2, 3}
    finally:
      await orch.llm.aclose()

  asyncio.run(_test_checkpoints())

  # 3. max_solve_turns soft [HARD WRAP-UP] at max_solve_turns - 15 AND hard stop handing off to Verifier!
  async def _test_turn_cap() -> None:
    cfg_turns = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock.local/v1",
        "MODEL_API_KEY": "test-proxy-token",
        "AEGIS_MAX_SOLVE_TURNS": "17",  # soft wrap-up at turn 2 (17 - 15), hard stop at turn 17
        "AEGIS_MAX_FIX_ROUNDS": "1",
        "AEGIS_ENABLE_VERIFIER": "1",
    })
    assert cfg_turns.max_solve_turns == 17
    seen_reqs: list[dict[str, Any]] = []
    call_idx = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
      body = json.loads(req.content.decode())
      seen_reqs.append(body)
      call_idx["n"] += 1
      n = call_idx["n"]
      if n == 1:
        # Phase 1 Intake
        delta, finish = {"content": "Plan: deliver /app/out.txt"}, "stop"
      elif 2 <= n <= 18:
        # 17 consecutive Solve tool calls (hits soft wrap-up at turn 2, hard cap at turn 17!)
        delta = {
            "tool_calls": [{
                "index": 0,
                "id": f"tc_{n}",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "/app/out.txt", "content": f"v{n}"}),
                },
            }]
        }
        finish = "tool_calls"
      elif n == 19:
        # Solve _wrap_up (tool_choice == "none")
        assert body.get("tool_choice") == "none"
        delta, finish = {"content": "Wrapped up at turn cap with /app/out.txt."}, "stop"
      else:
        # Phase 3 Verifier receives handoff and passes!
        delta, finish = {"content": "PASS"}, "stop"
      sse = (
          f"data: {json.dumps({'choices': [{'delta': delta, 'finish_reason': finish}], 'usage': {'prompt_tokens': 100, 'completion_tokens': 10}})}\n\n"
          "data: [DONE]\n\n"
      )
      return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    sess = FakeSession(
        instruction="Design structural system and deliver /app/out.txt " + ("spec " * 40),
        time_left_sec=3600.0,
    )
    llm = LLMClient(cfg_turns, transport=httpx.MockTransport(handler))
    orch = AegisOrchestrator(sess, cfg_turns, llm=llm)
    final = await orch.run()
    await llm.aclose()

    assert "Wrapped up at turn cap" in final
    # Soft [HARD WRAP-UP] appeared at solve turn 2 (request index 3: Intake=0, Solve t0=1, t1=2, t2=3)
    assert "[HARD WRAP-UP" in json.dumps(seen_reqs[3]["messages"])
    # Verifier ran after Solve hit max_solve_turns (total requests: 1 Intake + 17 Solve + 1 WrapUp + 1 Verifier = 20)
    assert len(seen_reqs) == 20

  asyncio.run(_test_turn_cap())

  # 4. Cumulative input-token watchdog: soft [HARD WRAP-UP] & hard cap handoff to Verifier!
  async def _test_token_watchdog() -> None:
    cfg_tok = HarnessConfig.from_env({
        "MODEL_NAME": "claude-opus-5-5",
        "MODEL_BASE_URL": "http://mock.local/v1",
        "MODEL_API_KEY": "test-proxy-token",
        "AEGIS_SOLVE_SOFT_INPUT_TOKENS": "150000",
        "AEGIS_SOLVE_HARD_INPUT_TOKENS": "300000",
        "AEGIS_MAX_FIX_ROUNDS": "1",
        "AEGIS_ENABLE_VERIFIER": "1",
    })
    seen_reqs: list[dict[str, Any]] = []
    call_idx = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
      body = json.loads(req.content.decode())
      seen_reqs.append(body)
      call_idx["n"] += 1
      n = call_idx["n"]
      if n == 1:
        delta, finish, ptok = {"content": "Plan: deliver /app/out.txt"}, "stop", 50_000
      elif n in (2, 3):
        # Turn 1 brings cumulative input tokens to 180k (>= 150k soft cap -> [HARD WRAP-UP] on turn 2!)
        # Turn 2 brings cumulative input tokens to 330k (>= 300k hard cap -> clean wrap-up + Verifier handoff!)
        delta = {
            "tool_calls": [{
                "index": 0,
                "id": f"tok_{n}",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "/app/out.txt", "content": f"t{n}"}),
                },
            }]
        }
        finish, ptok = "tool_calls", 150_000
      elif n == 4:
        assert body.get("tool_choice") == "none"
        delta, finish, ptok = {"content": "Wrapped up on token watchdog."}, "stop", 5_000
      else:
        delta, finish, ptok = {"content": "PASS"}, "stop", 5_000
      sse = (
          f"data: {json.dumps({'choices': [{'delta': delta, 'finish_reason': finish}], 'usage': {'prompt_tokens': ptok, 'completion_tokens': 20}})}\n\n"
          "data: [DONE]\n\n"
      )
      return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    sess = FakeSession(
        instruction="Design cooling plant and deliver /app/out.txt " + ("spec " * 40),
        time_left_sec=3600.0,
    )
    llm = LLMClient(cfg_tok, transport=httpx.MockTransport(handler))
    orch = AegisOrchestrator(sess, cfg_tok, llm=llm)
    final = await orch.run()
    await llm.aclose()

    assert "Wrapped up on token watchdog" in final
    assert llm.total_prompt_tokens >= 300_000
    assert "[HARD WRAP-UP" in json.dumps(seen_reqs[2]["messages"])
    # 1 Intake + 2 Solve + 1 Hard-Cap WrapUp + 1 Verifier = 5 requests
    assert len(seen_reqs) == 5

  asyncio.run(_test_token_watchdog())


def test_v25_mcp_schema_echo_and_world_reconciliation_prompts() -> None:
  """Verifies v2.5 self-healing MCP inputSchema echo & World-MCP/reconciliation prompts."""
  # 1. Prompt rules for Phase-1 live-app sweep & unrounded subtotals / confirmed-vs-ambiguous reconciliation
  assert "live world-app sweep" in INTAKE_SYSTEM_PROMPT.lower()
  assert "openproject" in INTAKE_SYSTEM_PROMPT.lower() and "nextcloud" in INTAKE_SYSTEM_PROMPT.lower()
  for prompt in (WORKER_SYSTEM_PROMPT, VERIFIER_SYSTEM_PROMPT):
    p_low = prompt.lower()
    assert "unrounded subtotals" in p_low
    assert "sensitivity flags" in p_low

  # 2. Self-healing inputSchema echo on both `mcp_call` (catalog) & direct MCP validation/JSON-RPC errors
  async def _run() -> None:
    def make_handler(tool_count: int):
      async def http_handler(url, method, headers, body, timeout_sec):
        req = json.loads(body.decode())
        m, rid = req["method"], req.get("id")
        if m == "initialize":
          return {
              "status": 200,
              "headers": {"Content-Type": "application/json"},
              "body": json.dumps({
                  "jsonrpc": "2.0",
                  "id": rid,
                  "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
              }).encode(),
              "truncated": False,
          }
        if m == "notifications/initialized":
          return {"status": 202, "headers": {}, "body": b"", "truncated": False}
        if m == "tools/list":
          tools = [
              {
                  "name": "mail_list_emails",
                  "description": "List emails in mailbox",
                  "inputSchema": {
                      "$schema": "http://json-schema.org/draft-07/schema#",
                      "type": "object",
                      "properties": {
                          "mailbox": {"type": "string", "enum": ["inbox", "sent"]},
                          "limit": {"type": "integer"},
                      },
                      "required": ["mailbox"],
                  },
              },
              {
                  "name": "huge_schema_tool",
                  "description": "Tool with very large schema",
                  "inputSchema": {
                      "type": "object",
                      "properties": {f"field_{i}": {"type": "string", "description": "x" * 80} for i in range(40)},
                  },
              },
          ] + [
              {"name": f"extra_{i}", "description": "extra", "inputSchema": {"type": "object", "properties": {}}}
              for i in range(max(0, tool_count - 2))
          ]
          return {
              "status": 200,
              "headers": {"Content-Type": "application/json"},
              "body": json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}}).encode(),
              "truncated": False,
          }
        if m == "tools/call":
          tname = req["params"]["name"]
          if tname == "mail_list_emails":
            # Tool-level isError=True validation error (like FastMCP Unexpected keyword argument)
            return {
                "status": 200,
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "Validation error: Unexpected keyword argument 'folder'"}],
                    },
                }).encode(),
                "truncated": False,
            }
          # JSON-RPC error object (-32602 Invalid params)
          return {
              "status": 200,
              "headers": {"Content-Type": "application/json"},
              "body": json.dumps({
                  "jsonrpc": "2.0",
                  "id": rid,
                  "error": {"code": -32602, "message": "Invalid params"},
              }).encode(),
              "truncated": False,
          }
        raise AssertionError(f"unexpected {m}")
      return http_handler

    # Catalog mode (`mcp_call`)
    sess_cat = FakeSession(mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:8000/mcp/"}])
    sess_cat.http_handler = make_handler(70)
    mgr_cat = MCPManager(sess_cat, direct_max_tools=64, direct_max_bytes=25_000)
    await mgr_cat.connect_all()
    assert mgr_cat.mode == "catalog"
    text, _imgs, is_err = await mgr_cat.execute_mcp_tool(
        "mcp_call", {"name": "apps__mail_list_emails", "arguments": {"folder": "sent"}}
    )
    assert is_err is True
    assert "Unexpected keyword argument" in text
    assert "[Tool inputSchema for apps__mail_list_emails]:" in text
    assert '"mailbox"' in text and '"$schema"' not in text

    # Oversized schema truncated cleanly <= 2000 chars on JSON-RPC error
    big_text, _imgs2, is_err2 = await mgr_cat.execute_mcp_tool(
        "mcp_call", {"name": "apps__huge_schema_tool", "arguments": {"bad": 1}}
    )
    assert is_err2 is True
    marker = "[Tool inputSchema for apps__huge_schema_tool]: "
    assert marker in big_text
    echoed_schema = big_text.split(marker, 1)[1]
    assert len(echoed_schema) <= 2000 and echoed_schema.endswith("...")

    # Direct mode also echoes schema on error
    sess_dir = FakeSession(mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:8000/mcp/"}])
    sess_dir.http_handler = make_handler(2)
    mgr_dir = MCPManager(sess_dir, direct_max_tools=64, direct_max_bytes=25_000)
    await mgr_dir.connect_all()
    assert mgr_dir.mode == "direct"
    d_text, _imgs3, d_err = await mgr_dir.execute_mcp_tool(
        "apps__mail_list_emails", {"folder": "sent"}
    )
    assert d_err is True
    assert "[Tool inputSchema for apps__mail_list_emails]:" in d_text

  asyncio.run(_run())


def test_openai_gpt5_specs_payload_and_xhigh_clamp_remedy() -> None:
  """Verifies OpenAI GPT-5.5 / 5.4 / 5.4-mini ModelSpec, payload hygiene & xhigh->high 400 fallback."""
  for mid, exp_efforts in (
      ("openai/gpt-6.3-astra", ("low", "medium", "high", "xhigh")),
      ("openai/gpt-6.2-sol", ("low", "medium", "high", "xhigh")),
      ("openai/gpt-5.6-sol", ("low", "medium", "high", "xhigh")),
      ("openai/gpt-5.5", ("low", "medium", "high", "xhigh")),
      ("openai/gpt-5.4", ("low", "medium", "high", "xhigh")),
      ("openai/gpt-5.4-mini", ("low", "medium", "high")),
  ):
    spec = resolve_model_spec(mid)
    assert spec.family == "openai"
    assert spec.context_window >= 400_000
    assert spec.effort_levels == exp_efforts
    assert spec.default_effort == "high"
    assert spec.input_price_per_m > 0 and spec.output_price_per_m > 0

  spec63 = resolve_model_spec("openai/gpt-6.3-astra")
  assert spec63.max_output_tokens == 65_536
  assert spec63.default_compact_at == 200_000
  assert spec63.input_price_per_m == 3.00
  assert spec63.cached_input_price_per_m == 0.30
  assert spec63.output_price_per_m == 15.00

  # Verify payload uses max_completion_tokens, omits temperature/top_p/top_k, no cache_control
  spec55 = resolve_model_spec("openai/gpt-5.5")
  payload = build_openai_payload(
      messages=[
          {"role": "system", "content": "You are an engineer."},
          {"role": "user", "content": "Check load."},
      ],
      tools=_sample_tools(),
      spec=spec55,
      model_name="gpt-5.5",
      max_output_tokens=32_768,
      effort="high",
  )
  assert payload["max_completion_tokens"] == 32_768
  assert "max_tokens" not in payload
  assert payload["reasoning_effort"] == "high"
  for omitted in ("temperature", "top_p", "top_k"):
    assert omitted not in payload
  assert _count_cache_controls(payload) == 0

  # Verify HTTP 400 rejecting 'xhigh' steps down cleanly to 'high' (without disabling reasoning!)
  async def _test_clamp() -> None:
    seen: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
      body = json.loads(req.content.decode())
      seen.append(body)
      eff = body.get("reasoning_effort") or (body.get("reasoning") or {}).get("effort")
      if eff == "xhigh":
        return httpx.Response(
            400,
            text="Invalid value: 'xhigh'. Supported values are: 'low', 'medium', 'high'.",
        )
      sse = (
          'data: {"type":"response.completed","response":{"status":"completed",'
          '"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"gpt55-ok"}]}],'
          '"usage":{"input_tokens":100,"output_tokens":10,"input_tokens_details":{"cached_tokens":40}}}}\n\n'
      )
      return httpx.Response(
          200, headers={"content-type": "text/event-stream"}, content=sse.encode()
      )

    cfg = HarnessConfig.from_env(
        {"MODEL_NAME": "gpt-5.5", "MODEL_BASE_URL": "https://api.openai.com/v1"}
    )
    llm = LLMClient(cfg, transport=httpx.MockTransport(handler))
    try:
      rep = await llm.complete(
          messages=[{"role": "user", "content": "verify"}],
          tools=None,
          session=FakeSession(),
          effort="xhigh",
      )
    finally:
      await llm.aclose()

    assert rep.text == "gpt55-ok"
    assert len(seen) == 2
    assert seen[0]["reasoning"]["effort"] == "xhigh"
    assert seen[1]["reasoning"]["effort"] == "high"

  asyncio.run(_test_clamp())


def test_v28_openai_responses_api_transport_vision_reasoning_and_sse() -> None:
  """Verifies OpenAI /v1/responses routing, input_image vision, encrypted reasoning round-trip, SSE & compaction."""
  # 1. Routing scope: ONLY OpenAI gpt-5.4+/5.5/5.6*/6* enable use_responses_api; Gemini/Claude/gpt-oss untouched!
  for on_id in (
      "openai/gpt-6.3-astra",
      "openai/gpt-6.2-sol",
      "openai/gpt-5.6-sol",
      "openai/gpt-5.5",
      "openai/gpt-5.4",
      "openai/gpt-5.4-mini",
  ):
    assert resolve_model_spec(on_id).use_responses_api is True
  for off_id in (
      "google-cloud/gemini-4-neon",
      "google-cloud/gemini-helium",
      "google-cloud/claude-opus-5-5",
      "google-cloud/gpt-oss-120b",
  ):
    assert resolve_model_spec(off_id).use_responses_api is False

  # 2. Request builder: instructions, flat tools, input_image, function_call_output, encrypted reasoning replay
  png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
  spec = resolve_model_spec("openai/gpt-6.3-astra")
  msgs = [
      {"role": "system", "content": "Be a licensed PE."},
      {"role": "user", "content": "Check drawing."},
      {
          "role": "assistant",
          "content": "Checking.",
          "output_items": [
              {"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC_BLOB_XYZ"},
              {"type": "function_call", "call_id": "call_1", "name": "render_pdf_page", "arguments": '{"page":1}'},
          ],
          "tool_calls": [
              {"id": "call_1", "type": "function", "function": {"name": "render_pdf_page", "arguments": '{"page": 1}'}}
          ],
      },
      {"role": "tool", "tool_call_id": "call_1", "content": "Rendered page 1"},
      {
          "role": "user",
          "_aegis_visual": True,
          "content": [
              {"type": "text", "text": "[Visual inspection: sheet A1]"},
              {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png_b64}"}},
          ],
      },
  ]
  payload = build_responses_payload(
      messages=msgs,
      tools=_sample_tools(),
      spec=spec,
      model_name="gpt-6.3-astra",
      max_output_tokens=65_536,
      effort="xhigh",
      tool_choice="auto",
  )
  assert payload["instructions"] == "Be a licensed PE."
  assert payload["store"] is False
  assert payload["include"] == ["reasoning.encrypted_content"]
  assert payload["reasoning"] == {"effort": "xhigh"}
  assert payload["max_output_tokens"] == 65_536
  assert payload["tools"][0]["type"] == "function" and payload["tools"][0]["name"] == "read_file"
  assert payload["tools"][0]["strict"] is False
  inp = payload["input"]
  assert any(i.get("type") == "reasoning" and i.get("encrypted_content") == "ENC_BLOB_XYZ" for i in inp)
  assert any(i.get("type") == "function_call" and i.get("arguments") == '{"page": 1}' for i in inp)
  assert any(i.get("type") == "function_call_output" and i.get("call_id") == "call_1" for i in inp)
  vis_user = inp[-1]
  assert vis_user["role"] == "user"
  assert vis_user["content"][0] == {"type": "input_text", "text": "[Visual inspection: sheet A1]"}
  assert vis_user["content"][1] == {
      "type": "input_image",
      "image_url": f"data:image/png;base64,{png_b64}",
  }

  # 3. Streaming SSE: parallel tool calls, encrypted reasoning round-trip, cached_tokens usage, incomplete -> length
  async def _test_sse_and_autoswitch() -> None:
    seen_urls: list[str] = []
    seen_bodies: list[dict[str, Any]] = []
    step = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
      seen_urls.append(str(req.url))
      seen_bodies.append(json.loads(req.content.decode()))
      step["n"] += 1
      if step["n"] == 1:
        sse = (
            'data: {"type":"response.output_text.delta","delta":"Running checks..."}\n\n'
            'data: {"type":"response.output_item.added","item":{"type":"function_call","id":"fc_1","call_id":"call_a","name":"read_file","arguments":""}}\n\n'
            'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"{\\"path\\":\\"a.txt\\"}"}\n\n'
            'data: {"type":"response.output_item.done","item":{"type":"reasoning","id":"rs_9","encrypted_content":"ENC_TURN1"}}\n\n'
            'data: {"type":"response.output_item.done","item":{"type":"function_call","id":"fc_1","call_id":"call_a","name":"read_file","arguments":"{\\"path\\":\\"a.txt\\"}"}}\n\n'
            'data: {"type":"response.output_item.done","item":{"type":"function_call","id":"fc_2","call_id":"call_b","name":"bash","arguments":"{\\"command\\":\\"ls\\"}"}}\n\n'
            'data: {"type":"response.completed","response":{"status":"completed","output":['
            '{"type":"reasoning","id":"rs_9","encrypted_content":"ENC_TURN1"},'
            '{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Running checks..."}]},'
            '{"type":"function_call","id":"fc_1","call_id":"call_a","name":"read_file","arguments":"{\\"path\\":\\"a.txt\\"}"},'
            '{"type":"function_call","id":"fc_2","call_id":"call_b","name":"bash","arguments":"{\\"command\\":\\"ls\\"}"}'
            '],"usage":{"input_tokens":5000,"output_tokens":250,"input_tokens_details":{"cached_tokens":3200}}}}\n\n'
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
      # Turn 2: response.incomplete -> finish == "length"
      sse2 = (
          'data: {"type":"response.output_text.delta","delta":"Truncated output"}\n\n'
          'data: {"type":"response.incomplete","response":{"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},'
          '"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Truncated output"}]}],'
          '"usage":{"input_tokens":6000,"output_tokens":65536,"input_tokens_details":{"cached_tokens":4500}}}}\n\n'
      )
      return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse2.encode())

    cfg = HarnessConfig.from_env(
        {"MODEL_NAME": "gpt-6.3-astra", "MODEL_BASE_URL": "https://api.openai.com/v1"}
    )
    sess = FakeSession()
    llm = LLMClient(cfg, transport=httpx.MockTransport(handler))
    try:
      hist: list[dict[str, Any]] = [
          {"role": "system", "content": "sys"},
          {"role": "user", "content": "solve"},
      ]
      rep1 = await llm.complete(
          messages=hist, tools=_sample_tools(), session=sess, phase="solve", effort="high"
      )
      assert seen_urls[0] == "https://api.openai.com/v1/responses"
      assert rep1.finish == "tool_calls"
      assert len(rep1.calls) == 2
      assert sess.usages[0] == ("gpt-6.3-astra", 5000, 250, 3200)

      hist.append(rep1.to_message())
      hist.append({"role": "tool", "tool_call_id": "call_a", "content": "file a"})
      hist.append({"role": "tool", "tool_call_id": "call_b", "content": "ls out"})

      rep2 = await llm.complete(
          messages=hist, tools=_sample_tools(), session=sess, phase="solve", effort="high"
      )
      assert rep2.finish == "length"
      # Turn 2 input must replay encrypted_content from Turn 1 + both function_call_outputs!
      t2_inp = seen_bodies[1]["input"]
      assert any(i.get("type") == "reasoning" and i.get("encrypted_content") == "ENC_TURN1" for i in t2_inp)
      assert sum(1 for i in t2_inp if i.get("type") == "function_call_output") == 2
    finally:
      await llm.aclose()

    # 4. Auto-switch on Chat Completions 400 conflict message (without dropping reasoning_effort!)
    auto_urls: list[str] = []

    def auto_handler(req: httpx.Request) -> httpx.Response:
      auto_urls.append(str(req.url))
      if req.url.path.endswith("/chat/completions"):
        return httpx.Response(
            400,
            text="On this model, function tools conflict with the requested 'reasoning_effort' in Chat Completions. Check /v1/responses.",
        )
      sse = (
          'data: {"type":"response.completed","response":{"status":"completed",'
          '"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"auto-switched"}]}],'
          '"usage":{"input_tokens":50,"output_tokens":5}}}\n\n'
      )
      return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    cfg_unk = HarnessConfig.from_env(
        {"MODEL_NAME": "custom-reasoning-x", "MODEL_BASE_URL": "https://api.openai.com/v1"}
    )
    llm_unk = LLMClient(cfg_unk, transport=httpx.MockTransport(auto_handler))
    try:
      rep_auto = await llm_unk.complete(
          messages=[{"role": "user", "content": "hi"}],
          tools=_sample_tools(),
          session=FakeSession(),
          effort="high",
      )
      assert rep_auto.text == "auto-switched"
      assert auto_urls == [
          "https://api.openai.com/v1/chat/completions",
          "https://api.openai.com/v1/responses",
      ]
      assert llm_unk.use_responses is True
      assert llm_unk.effort_supported is True
    finally:
      await llm_unk.aclose()

    # 5. Stage-2 compaction strips stale output_items while preserving function_call <-> output pairing!
    cm = ContextManager(compact_at_tokens=500)
    comp_msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
    ]
    for i in range(6):
      comp_msgs.append({
          "role": "assistant",
          "content": f"step {i}",
          "output_items": [
              {"type": "reasoning", "id": f"r{i}", "encrypted_content": f"ENC_{i}"},
              {"type": "function_call", "call_id": f"cid_{i}", "name": "read_file", "arguments": "{}"},
          ],
          "tool_calls": [
              {"id": f"cid_{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
          ],
      })
      comp_msgs.append({"role": "tool", "tool_call_id": f"cid_{i}", "content": f"res {i}"})

    def sum_handler(_req: httpx.Request) -> httpx.Response:
      sse = (
          'data: {"type":"response.completed","response":{"status":"completed",'
          '"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Summary of steps 0-3."}]}],'
          '"usage":{"input_tokens":200,"output_tokens":20}}}\n\n'
      )
      return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    llm_s = LLMClient(cfg, transport=httpx.MockTransport(sum_handler))
    try:
      did, _ = await cm.stage2_summarize(comp_msgs, llm_s, FakeSession())
      assert did is True
    finally:
      await llm_s.aclose()

    _, post_comp_inp = build_responses_input(comp_msgs)
    fc_ids = [i["call_id"] for i in post_comp_inp if i.get("type") == "function_call"]
    fco_ids = [i["call_id"] for i in post_comp_inp if i.get("type") == "function_call_output"]
    assert fc_ids and fc_ids == fco_ids
    assert not any(i.get("type") == "reasoning" for i in post_comp_inp)

  asyncio.run(_test_sse_and_autoswitch())


def test_cancel_emits_done_within_10s_and_inflight_semaphore() -> None:
  """Verifies WebSocket `cancel` emits `done` promptly and Session caps 8 in-flight."""

  async def _run() -> None:
    class FakeWS:
      def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []

      async def recv(self) -> str:
        item = await self.incoming.get()
        assert item is not None
        return item

      async def send(self, frame: str) -> None:
        self.sent.append(json.loads(frame))

      def __aiter__(self):
        return self

      async def __anext__(self) -> str:
        item = await self.incoming.get()
        if item is None:
          raise StopAsyncIteration
        return item

    # Check 8-in-flight semaphore on taskbridge.Session
    s_check = taskbridge.Session(FakeWS(), {"type": "task", "instruction": "x"})
    assert getattr(s_check, "_inflight")._value == 8

    ws = FakeWS()
    await ws.incoming.put(
        json.dumps({
            "type": "task",
            "instruction": "Long cooling plant analysis " + ("x" * 500),
            "workdir": "/app",
            "limits": {"agent_timeout_sec": 3600},
            "mcp_servers": [],
        })
    )

    started = asyncio.Event()

    async def slow_handler(session: taskbridge.Session) -> str:
      session.final_message = "Partial verified deliverable checkpoint saved."
      started.set()
      await asyncio.sleep(60)
      return "never reached"

    t0 = asyncio.get_running_loop().time()
    session_task = asyncio.create_task(taskbridge._session(ws, slow_handler))
    await started.wait()
    await ws.incoming.put(json.dumps({"type": "cancel", "reason": "timeout"}))
    await asyncio.wait_for(session_task, timeout=5.0)
    elapsed = asyncio.get_running_loop().time() - t0

    assert elapsed < 4.0
    done_frames = [m for m in ws.sent if m.get("type") == "done"]
    assert len(done_frames) == 1
    assert (
        done_frames[0]["final_message"]
        == "Partial verified deliverable checkpoint saved."
    )

  asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. AEGIS-PLE v3.0 Stage-2 Red-Team Reliability & Pareto Closure Tests
# ---------------------------------------------------------------------------


def test_v30_cancel_precedence_lock_safety_request_timeout_and_mcp_notify() -> None:
  async def _run() -> None:
    class FakeWS:
      def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []

      async def recv(self) -> str:
        item = await self.incoming.get()
        assert item is not None
        return item

      async def send(self, frame: str) -> None:
        self.sent.append(json.loads(frame))

      def __aiter__(self) -> "FakeWS":
        return self

      async def __anext__(self) -> str:
        item = await self.incoming.get()
        if item is None:
          raise StopAsyncIteration
        return item

    # 1. Concurrent cancel + RuntimeError in handler MUST emit `done`, NEVER `error`!
    ws = FakeWS()
    await ws.incoming.put(
        json.dumps({"type": "task", "instruction": "Run test", "workdir": "/app"})
    )
    cancel_seen = asyncio.Event()

    async def crashing_on_cancel(session: taskbridge.Session) -> str:
      session.final_message = "Saved v1 before cancel."
      await session.cancelled.wait()
      cancel_seen.set()
      raise RuntimeError("concurrent handler failure during cancel")

    t0 = asyncio.get_running_loop().time()
    stask = asyncio.create_task(taskbridge._session(ws, crashing_on_cancel))
    await asyncio.sleep(0.05)
    await ws.incoming.put(json.dumps({"type": "cancel", "reason": "timeout"}))
    await asyncio.wait_for(stask, timeout=4.0)
    assert asyncio.get_running_loop().time() - t0 < 3.0
    assert cancel_seen.is_set()
    assert len([m for m in ws.sent if m.get("type") == "done"]) == 1
    assert len([m for m in ws.sent if m.get("type") == "error"]) == 0

    # 2. Stalled _lock holder must NOT prevent priority `done` emission
    ws2 = FakeWS()
    s2 = taskbridge.Session(ws2, {"type": "task", "instruction": "x"})
    await s2._lock.acquire()  # simulate stuck non-terminal sender
    try:
      ok = await s2.send_terminal(
          {"type": "done", "final_message": "priority ok"}, timeout=2.5
      )
      assert ok is True
      # Exactly-once guard: second terminal call is a no-op
      ok2 = await s2.send_terminal(
          {"type": "done", "final_message": "dup"}, timeout=1.0
      )
      assert ok2 is False
    finally:
      s2._lock.release()
    assert len([m for m in ws2.sent if m.get("type") == "done"]) == 1

    # 3. Session.request() enforces bounded local timeout when evaluator drops frame
    ws3 = FakeWS()
    s3 = taskbridge.Session(ws3, {"type": "task", "instruction": "x"})
    s3.default_request_timeout_sec = 0.12
    raised = False
    try:
      await s3.read_result("/app/missing.txt")
    except taskbridge.TaskError as exc:
      raised = "did not respond within" in str(exc)
    assert raised is True

    # 4. MCPClient.rpc(notify=True) checks HTTP status >= 400 (does not swallow 401!)
    sess_mcp = FakeSession(
        mcp_servers=[{"name": "apps", "url": "http://127.0.0.1:8000/mcp/"}]
    )

    async def notify_401(url, method, headers, body, timeout_sec):
      return {
          "status": 401,
          "headers": {"Content-Type": "text/plain"},
          "body": b"Unauthorized",
          "truncated": False,
      }

    sess_mcp.http_handler = notify_401
    cli = taskbridge.MCPClient(sess_mcp, "http://127.0.0.1:8000/mcp/")
    got_401 = False
    try:
      await cli.rpc("notifications/initialized", notify=True)
    except taskbridge.MCPError as exc:
      got_401 = exc.is_http_error and exc.status_code == 401
    assert got_401 is True

  asyncio.run(_run())


def test_v30_llm_quota429_retry_after_sse_parallel_calls_and_args() -> None:
  from aegis.llm_client import (
      HTTPStatusError,
      LLMError,
      MAX_RETRY_TOTAL_SEC,
      StreamCut,
      _parse_retry_after,
      classify_stream_error,
      coerce_strict_tool_args,
      merge_extra,
  )

  # 1. Quota 429 in-stream error MUST classify as retryable StreamCut, NOT StreamBadRequest!
  err = classify_stream_error({
      "code": 429,
      "message": "Quota exceeded for quota metric 'Input tokens per minute' (limit exceeded)",
  })
  assert isinstance(err, StreamCut)
  assert MAX_RETRY_TOTAL_SEC >= 1000.0
  assert _parse_retry_after("12") == 12.0

  # 1b. Non-retryable billing/credit exhaustion fails fast (NEVER retries 19 min!)
  err_bill = classify_stream_error({
      "code": 429,
      "type": "rate_limit_error",
      "message": "You have no credits remaining on this account.",
  })
  assert type(err_bill) is LLMError  # NOT StreamCut, NOT StreamBadRequest!

  async def _run_billing_fast_fail() -> None:
    hits = {"n": 0}

    def bill_handler(_req: httpx.Request) -> httpx.Response:
      hits["n"] += 1
      return httpx.Response(429, text="You have no credits remaining")

    cfg_b = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon", "MODEL_BASE_URL": "http://mock/v1"})
    llm_b = LLMClient(cfg_b, transport=httpx.MockTransport(bill_handler), retry_waits=(0.01, 0.01))
    try:
      try:
        await llm_b.complete(messages=[{"role": "user", "content": "hi"}], tools=None, session=FakeSession())
        raise AssertionError("expected billing HTTPStatusError")
      except HTTPStatusError as exc:
        assert exc.status_code == 429
      assert hits["n"] == 1  # failed fast without retrying!
    finally:
      await llm_b.aclose()

  asyncio.run(_run_billing_fast_fail())

  # 2. merge_extra NEVER overwrites non-empty thought_signature with ""
  merged = merge_extra(
      {"google": {"thought_signature": "sig_valid_999"}},
      {"google": {"thought_signature": ""}},
  )
  assert merged["google"]["thought_signature"] == "sig_valid_999"

  # 3. Parallel calls: out-of-order [1, 0] sorted to [0, 1] & reused index=0 protected!
  r = Reply()
  r.add_call_delta({
      "index": 1,
      "id": "call_second",
      "function": {"name": "read_file", "arguments": '{"path":"b.txt"}'},
  })
  r.add_call_delta({
      "index": 0,
      "id": "call_first",
      "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
  })
  # Reused index=0 with a NEW call_id + nameless continuation chunk
  r.add_call_delta({
      "index": 0,
      "id": "call_reused",
      "function": {"name": "bash", "arguments": '{"command":'},
  })
  r.add_call_delta({
      "index": 0,
      "function": {"arguments": '"echo ok"}'},
  })
  r.finalize_calls(1)
  ordered_ids = [c["id"] for c in r.calls.values()]
  assert ordered_ids == ["call_first", "call_reused", "call_second"]
  assert json.loads(list(r.calls.values())[0]["arguments"]) == {"path": "a.txt"}
  assert json.loads(list(r.calls.values())[1]["arguments"]) == {"command": "echo ok"}
  assert json.loads(list(r.calls.values())[2]["arguments"]) == {"path": "b.txt"}

  # 4. parse_tool_arguments rejects 1e400 (Infinity) and handles dict args
  bad_inf = {"arguments": '{"x": 1e400}'}
  assert isinstance(parse_tool_arguments(bad_inf), str)
  assert bad_inf["arguments"] == "{}"
  dict_call: dict[str, Any] = {"arguments": {"k": 1}}
  assert parse_tool_arguments(dict_call) == {"k": 1}
  # Strict boolean coercion: "false" -> False, NEVER True!
  schema = {"type": "object", "properties": {"append": {"type": "boolean"}}}
  assert coerce_strict_tool_args({"append": "false"}, schema) == {"append": False}
  assert coerce_strict_tool_args({"append": "true"}, schema) == {"append": True}
  assert isinstance(coerce_strict_tool_args({"append": "maybe"}, schema), str)

  # 5. _strip_nested_keys MUST NOT strip thinkingBudget from tool schemas
  neon = resolve_model_spec("gemini-4-neon")
  tool_with_param = [{
      "type": "function",
      "function": {
          "name": "cfg_tool",
          "parameters": {
              "type": "object",
              "properties": {"thinkingBudget": {"type": "integer"}},
              "required": ["thinkingBudget"],
          },
      },
  }]
  payload = build_openai_payload(
      messages=[{"role": "user", "content": "hi"}],
      tools=tool_with_param,
      spec=neon,
      model_name="gemini-4-neon",
      max_output_tokens=65_536,
      extra_params={"thinkingBudget": 1000, "extra_body": {"google": {"thinkingBudget": 500}}},
  )
  assert "thinkingBudget" not in payload
  assert "thinkingBudget" not in payload.get("extra_body", {}).get("google", {})
  assert "thinkingBudget" in payload["tools"][0]["function"]["parameters"]["properties"]

  # 6. _use_responses restricted strictly to spec.family == "openai"
  cfg_gem = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon", "MODEL_BASE_URL": "http://mock/v1"})
  llm_gem = LLMClient(cfg_gem)
  assert llm_gem._use_responses("model only supported in /v1/responses") is False
  assert llm_gem.use_responses is False
  # _clamp_effort clamps xhigh -> high even when literal "xhigh" omitted
  llm_gem._last_sent_effort = "xhigh"
  assert llm_gem._clamp_effort("invalid value for reasoning_effort") is True
  assert llm_gem._effort_cap == "high"

  # 7. Multiline SSE data: concatenation & Retry-After header honoring
  async def _run_sse() -> None:
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
      calls["n"] += 1
      if calls["n"] == 1:
        return httpx.Response(
            429,
            headers={"Retry-After": "0.05"},
            text="Rate limit hit",
        )
      # Multiline JSON split across two SSE data: lines
      sse = (
          'data: {"choices":[{"delta":{"content":"hello multiline"},\n'
          'data: "finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5}}\n\n'
          "data: [DONE]\n\n"
      )
      return httpx.Response(
          200,
          headers={"content-type": "text/event-stream"},
          content=sse.encode(),
      )

    llm = LLMClient(
        cfg_gem,
        transport=httpx.MockTransport(handler),
        retry_waits=(0.01, 0.01),
    )
    try:
      rep = await llm.complete(
          messages=[{"role": "user", "content": "hi"}],
          tools=None,
          session=FakeSession(),
      )
      assert rep.text == "hello multiline"
      assert calls["n"] == 2
    finally:
      await llm.aclose()

  asyncio.run(_run_sse())

  # 8. TokenTelemetry by_phase breakdown & phase cost
  tel = TokenTelemetry(neon)
  tel.record("intake", input_tokens=100_000, output_tokens=5_000, cache_read_tokens=50_000)
  tel.record("solve", input_tokens=1_000_000, output_tokens=20_000, cache_read_tokens=900_000)
  assert tel.estimated_cost_usd("intake") > 0
  assert tel.estimated_cost_usd("solve") > 0
  s = tel.summary()
  assert "by_phase={" in s and "intake:" in s and "solve:" in s


def test_v30_world_mcp_prefixed_discovery_allowlist_safe_replay_and_find() -> None:
  from aegis.mcp_client import _format_mcp_result, is_tool_read_only

  # 1. Strict read-only allowlist blocks mutating verbs & unknown verbs & readOnlyHint=False
  for blocked in (
      {"name": "reply_email"},
      {"name": "append_row"},
      {"name": "complete_task"},
      {"name": "cancel_event"},
      {"name": "mark_as_read"},
      {"name": "open_issue"},
      {"name": "open_ticket"},
      {"name": "do_something_unknown"},
      {"name": "mail_list_emails", "annotations": {"readOnlyHint": False}},
  ):
    assert is_tool_read_only(blocked) is False, f"should block {blocked}"
  for allowed in (
      {"name": "mail_list_emails"},
      {"name": "openproject_get_work_package"},
      {"name": "custom_op", "annotations": {"readOnlyHint": True}},
  ):
    assert is_tool_read_only(allowed) is True, f"should allow {allowed}"

  # 2. _format_mcp_result preserves structuredContent alongside non-empty text
  txt, _, _ = _format_mcp_result({
      "content": [{"type": "text", "text": "ok"}],
      "structuredContent": {"ticket_id": 77, "status": "approved"},
  })
  assert "ok" in txt and "ticket_id" in txt and "77" in txt

  # 3. End-to-end: boot retry on connection refused, service-prefixed round-robin
  # discovery, NO mutation replay on app 404 or real session expiry, balanced mcp_find!
  async def _run() -> None:
    state = {"boot_fails": 2, "mut_calls": 0, "ro_calls": 0}

    async def http_handler(url, method, headers, body, timeout_sec):
      req = json.loads(body.decode())
      m = req["method"]
      rid = req.get("id")
      if "8002" in url and m == "initialize" and state["boot_fails"] > 0:
        state["boot_fails"] -= 1
        raise taskbridge.TaskError("Connect call failed: connection refused")
      if m == "initialize":
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json", "Mcp-Session-Id": "sid-1"},
            "body": json.dumps({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
            }).encode(),
            "truncated": False,
        }
      if m == "notifications/initialized":
        return {"status": 202, "headers": {}, "body": b"", "truncated": False}
      if m == "tools/list":
        if "8001" in url:
          tools = [
              {"name": "mail_list_emails", "description": "List inbox", "inputSchema": {"type": "object", "properties": {}}},
              {"name": "mail_send_email", "description": "Send email", "inputSchema": {"type": "object", "required": ["to"], "properties": {"cc": {"type": "string"}, "to": {"type": "string"}}}},
          ] + [
              {"name": f"calendar_list_events_{i}", "description": f"List item {i}", "inputSchema": {"type": "object", "properties": {"filter": {"type": "string"}}}}
              for i in range(12)
          ]
        else:
          tools = [
              {"name": "openproject_list_projects", "description": "List projects", "inputSchema": {"type": "object", "properties": {}}},
              {"name": "openproject_get_work_package", "description": "Read work package", "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}},
          ]
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}}).encode(),
            "truncated": False,
        }
      if m == "tools/call":
        tname = req["params"]["name"]
        if tname == "mail_send_email":
          state["mut_calls"] += 1
          # App-level JSON-RPC error mentioning "404" MUST NOT trigger replay!
          return {
              "status": 200,
              "headers": {"Content-Type": "application/json"},
              "body": json.dumps({
                  "jsonrpc": "2.0",
                  "id": rid,
                  "error": {"code": -32000, "message": "Target mailbox 404 not found"},
              }).encode(),
              "truncated": False,
          }
        if tname == "openproject_get_work_package":
          state["ro_calls"] += 1
          if state["ro_calls"] == 1:
            return {
                "status": 400,
                "headers": {"Content-Type": "text/plain"},
                "body": b"No valid session ID provided",
                "truncated": False,
            }
        return {
            "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": f"OK:{tname}"}]},
            }).encode(),
            "truncated": False,
        }
      raise AssertionError(f"unexpected {m}")

    sess = FakeSession(mcp_servers=[
        {"name": "srv_a", "url": "http://127.0.0.1:8001/mcp/"},
        {"name": "srv_b", "url": "http://127.0.0.1:8002/mcp/"},
    ])
    sess.http_handler = http_handler
    mgr_default = MCPManager(sess)
    assert sum(mgr_default._startup_retry_waits) == 30.0
    mgr = MCPManager(
        sess,
        direct_max_tools=4,
        direct_max_bytes=25_000,
        startup_retry_waits=(0.01, 0.01, 0.01),
    )
    await mgr.connect_all()
    assert state["boot_fails"] == 0
    assert "srv_b__openproject_list_projects" in mgr.tools_map

    # Service-prefixed discovery probes BOTH servers round-robin!
    report = await mgr.run_world_discovery(enabled=True, is_trivial=False)
    assert "OK:mail_list_emails" in report
    assert "OK:openproject_list_projects" in report

    # App-level 404 on mutation does NOT double-execute!
    _, _, is_err = await mgr.call_by_name("srv_a__mail_send_email", {"to": "a@b.com"})
    assert is_err is True and state["mut_calls"] == 1

    # Confirmed session expiry on READ-ONLY tool replays cleanly once!
    ro_txt, _, ro_err = await mgr.call_by_name("srv_b__openproject_get_work_package", {"id": 5})
    assert ro_err is False and ro_txt == "OK:openproject_get_work_package"
    assert state["ro_calls"] == 2

    # mcp_find returns balanced multi-server matches + required-first schema!
    found = mgr.find_tools("list")
    assert "srv_a__mail_list_emails" in found
    assert "srv_b__openproject_list_projects" in found
    send_found = mgr.find_tools("mail_send_email")
    assert send_found.index('"required":["to"]') < send_found.index('"properties":')

  asyncio.run(_run())


def test_v30_compaction_stage1_target_stage2_before_trim_and_image_hysteresis() -> None:
  from aegis.llm_client import LLMError

  async def _run() -> None:
    # 1. Stage-1 stops at target (0.65 * threshold) in proactive force=False mode!
    cm = ContextManager(compact_at_tokens=10_000, keep_recent_results=2)
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
    ]
    for i in range(8):
      msgs.append({"role": "assistant", "content": f"a{i}"})
      msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"SPEC_{i}:" + ("Z" * 6000)})
    did, count = cm.stage1_trim(msgs, force=False, context_window=200_000)
    assert did is True
    # 8 * 1500 = 12,000 tok; target = 6,500 -> trimming 4 oldest saves ~5,600 tok and STOPS!
    assert 1 <= count < 6
    assert "SPEC_5:" in msgs[13]["content"] and "trimmed" not in msgs[13]["content"]

    # 2. Stage-2 summarizes UNTOUCHED prefix before trimming (sees full spec!) +
    # deterministic fallback works when summarizer fails!
    seen_summary_payloads: list[str] = []

    def summary_capture(req: httpx.Request) -> httpx.Response:
      seen_summary_payloads.append(req.content.decode("utf-8", "replace"))
      sse = 'data: {"choices":[{"delta":{"content":"Preserved CRITICAL_SPEC_VALUE_9876."},"finish_reason":"stop"}],"usage":{"prompt_tokens":500,"completion_tokens":20}}\n\n'
      return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    cm2 = ContextManager(compact_at_tokens=1_000, keep_recent_results=2)
    msgs2: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Design bridge"},
    ]
    for i in range(6):
      msgs2.append({"role": "assistant", "content": "step " + ("A" * 6500)})
      msgs2.append({
          "role": "tool",
          "tool_call_id": f"t{i}",
          "content": ("X" * 1000) + f" CRITICAL_SPEC_VALUE_9876_{i} " + ("Y" * 1000),
      })
    cfg = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon", "MODEL_BASE_URL": "http://mock/v1"})
    llm = LLMClient(cfg, transport=httpx.MockTransport(summary_capture))
    try:
      ok = await cm2.compact(msgs2, llm, FakeSession(), force=False)
      assert ok is True
      assert seen_summary_payloads and "CRITICAL_SPEC_VALUE_9876_0" in seen_summary_payloads[0]
      assert "CRITICAL_SPEC_VALUE_9876" in msgs2[1]["content"]
    finally:
      await llm.aclose()

    # Deterministic fallback when summarizer raises LLMError
    class _FailLLM:
      context_window = 200_000
      output_ceiling = 32_000
      last_prompt_tokens = 9000

      async def complete(self, **_kw: Any) -> Any:
        raise LLMError("outage")

    msgs_fb: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Design dam"},
    ] + [
        {"role": "assistant" if i % 2 == 0 else "user", "content": f"m{i} " + ("Q" * 1200)}
        for i in range(14)
    ]
    cm_fb = ContextManager(compact_at_tokens=1_000)
    ok_fb = await cm_fb.compact(msgs_fb, _FailLLM(), FakeSession(), force=True)  # type: ignore[arg-type]
    assert ok_fb is True and len(msgs_fb) < 12 and msgs_fb[1].get("_aegis_compacted") is True

    # 3. Image hysteresis (12 -> 6 MiB) & unread multi-image message NEVER wiped to 0!
    cm_img = ContextManager()
    chunk = "B" * 3000  # 3 KB each; test with max=10000, low_water=5000
    hyst_msgs: list[dict[str, Any]] = [{"role": "system", "content": "s"}]
    for i in range(4):
      hyst_msgs.append({"role": "assistant", "content": f"a{i}"})
      hyst_msgs.append({
          "role": "user",
          "_aegis_visual": True,
          "content": [
              {"type": "text", "text": f"[Visual inspection: img {i}]"},
              {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{chunk}"}},
          ],
      })
    # 4 * 3000 = 12000 > 10000 -> prunes read images down to <= 5000 (keeps newest unread = 3000)
    pruned = cm_img.enforce_image_byte_budget(hyst_msgs, max_b64_bytes=10_000, low_water_bytes=5_000)
    assert pruned == 3
    assert cm_img.total_image_b64_bytes(hyst_msgs) == 3000
    # Adding 2 more 3000 B images stays under 10000 -> 0 cache-busting prunes!
    hyst_msgs.append({"role": "assistant", "content": "next"})
    hyst_msgs.append({
        "role": "user",
        "_aegis_visual": True,
        "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{chunk}"}},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{chunk}"}},
        ],
    })
    assert cm_img.enforce_image_byte_budget(hyst_msgs, max_b64_bytes=10_000, low_water_bytes=5_000) == 0

    # Oversized single unread multi-image message prunes oldest images, keeps >=1 newest!
    unread_msgs: list[dict[str, Any]] = [
        {"role": "assistant", "content": "inspect"},
        {
            "role": "user",
            "_aegis_visual": True,
            "content": [
                {"type": "text", "text": "[Visual inspection: old]"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{'A' * 6000}"}},
                {"type": "text", "text": "[Visual inspection: new]"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{'B' * 6000}"}},
            ],
        },
    ]
    cm_img.enforce_image_byte_budget(unread_msgs, max_b64_bytes=8_000, low_water_bytes=4_000)
    assert cm_img.total_image_b64_bytes(unread_msgs) == 6000  # newest retained, NOT 0!

    # 4. Calibrated token estimator adapts to real prompt_tokens
    cm_cal = ContextManager()
    raw = cm_cal.raw_estimate_tokens(msgs)
    cm_cal.calibrate(msgs, actual_prompt_tokens=int(raw * 1.5))
    assert cm_cal.estimate_tokens(msgs) > int(raw * 1.35)

    # 5. _fit_summary_prefix drops trailing _aegis_visual alongside assistant+tool
    vis_prefix: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "a0 " + ("X" * 4000)},
        {"role": "tool", "tool_call_id": "c0", "content": "t0"},
        {"role": "user", "_aegis_visual": True, "content": "[img0]"},
        {"role": "assistant", "content": "a1"},
        {"role": "tool", "tool_call_id": "c1", "content": "t1"},
        {"role": "assistant", "content": "a2"},
    ]
    fitted = cm_cal._fit_summary_prefix(vis_prefix, context_window=2_000, output_ceiling=500)
    # Never leaves consecutive user turns (messages[1] followed by _aegis_visual)
    for a_m, b_m in zip(fitted, fitted[1:]):
      assert not (a_m.get("role") == "user" and b_m.get("role") == "user")

  asyncio.run(_run())


def test_v30_six_hour_verifier_trivial_guard_verdict_parser_and_closure_loop() -> None:
  from aegis.llm_client import LLMError
  from aegis.orchestrator import (
      WRAPUP_MAX_SEC,
      _compute_verifier_schedule,
  )

  # 1. 6-hour (21,600 s) scheduling bug FIXED: verifier_reserve >> min_verifier_needed + WRAPUP_MAX_SEC!
  enabled, min_needed, reserve = _compute_verifier_schedule(
      21_600.0, 180.0, enable_verifier=True, max_fix_rounds=1
  )
  assert enabled is True
  assert reserve - WRAPUP_MAX_SEC > min_needed
  assert min_needed == 480.0

  # 2. Safe is_trivial_task & verdict parser fixes
  assert is_trivial_task("Create hello.txt", 0, inventory_incomplete=True) is False
  assert is_trivial_task("Create mcp.txt", 0, mcp_tool_count=20) is False
  assert is_trivial_task("Read /app/instructions.md and execute.", 1) is False
  assert _is_pass_verdict("PASS\ncritical row missing") is False
  assert _is_pass_verdict("PASS\n[CRITICAL G-GATE] Missing file") is False
  assert _is_pass_verdict("PASS\n\nAll deliverables and hard gates verified.") is True
  assert _is_pass_verdict("PASS — all [CRITICAL G-GATE] checks verified, 0 defects, no failed gates") is True
  assert _is_pass_verdict("VERDICT: PASS — 100% compliant. Zero critical G-gate failures.") is True

  # 2b. Plain-text `handle_list_files` output + metadata parsing (no header/size pollution,
  # symlink stripped, truncation & text_clipped propagate to inv_incomplete=True!)
  from aegis.orchestrator import _extract_file_paths_from_inventory

  plain_trunc = (
      "Directory: /app (300 files, truncated — pass cursor=300 to continue)\n"
      "       1,234 B  inputs/spec.pdf\n"
      "          -1 B  inputs/broken_ref.csv [SYMLINK]\n"
      "     102,400 B  drawings/E-101.dxf\n"
      "... [truncated 1200 chars]"
  )
  parsed_paths, parsed_cnt, parsed_trunc = _extract_file_paths_from_inventory(
      plain_trunc,
      metadata={"root": "/app", "count": 300, "truncated": True, "text_clipped": True},
  )
  assert parsed_paths == {"inputs/spec.pdf", "inputs/broken_ref.csv", "drawings/E-101.dxf"}
  assert parsed_cnt == 300
  assert parsed_trunc is True
  assert is_trivial_task("Create hello.txt", parsed_cnt, inventory_incomplete=parsed_trunc) is False

  # Non-truncated plain-text `handle_list_files` output via real _inventory_workspace()
  async def _run_inv_check() -> None:
    sess_inv = FakeSession(instruction="Write hello.txt")

    async def _list_exec(_cmd: str, timeout_sec: int = 30) -> dict[str, Any]:
      payload = {
          "root": "/app",
          "count": 2,
          "cursor": 0,
          "next_cursor": 2,
          "truncated": True,
          "files": [
              {"path": "inputs/spec.pdf", "size": 1234, "symlink": False},
              {"path": "inputs/link.csv", "size": 42, "symlink": True},
          ],
      }
      return {"exit_code": 0, "output": json.dumps(payload), "truncated": False, "timed_out": False}

    sess_inv.exec = _list_exec  # type: ignore[method-assign]
    cfg_inv = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon", "MODEL_BASE_URL": "http://mock/v1"})
    orch_inv = AegisOrchestrator(sess_inv, cfg_inv)
    try:
      _, inv_cnt, inv_paths, inv_inc = await orch_inv._inventory_workspace()
      assert inv_paths == {"inputs/spec.pdf", "inputs/link.csv"}
      assert inv_cnt == 2
      assert inv_inc is True
    finally:
      await orch_inv.llm.aclose()

  asyncio.run(_run_inv_check())

  # 3. Non-Destructive Closure Loop prompts & v3.0 tool wiring
  assert "Project-Catalogue" in VERIFIER_SYSTEM_PROMPT
  assert "DCR <= 1.00" in WORKER_SYSTEM_PROMPT
  assert "audit_constraint_register" in WORKER_SYSTEM_PROMPT
  assert "audit_tables_reconcile" in WORKER_SYSTEM_PROMPT
  assert "audit_constraint_register" in VERIFIER_SYSTEM_PROMPT
  assert "audit_tables_reconcile" in VERIFIER_SYSTEM_PROMPT

  # 4. Solve catches LLMError gracefully + 3-turn effort step-down persistence +
  # $-weighted cost watchdog + pre-fix rollback on deleted deliverable!
  async def _run() -> None:
    cfg = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock/v1",
        "AEGIS_ENABLE_VERIFIER": "0",
        "AEGIS_SOLVE_SOFT_COST_USD": "0.50",
        "AEGIS_SOLVE_HARD_COST_USD": "1.00",
    })

    # 4a. Graceful LLMError recovery in Solve
    class _CrashSolveLLM:
      api_style = "openai"
      context_window = 1_048_576
      output_ceiling = 65_536
      max_output = 65_536
      last_prompt_tokens = 0
      telemetry = TokenTelemetry(cfg.spec)

      async def complete(self, **kw: Any) -> Reply:
        if kw.get("phase") == "intake":
          r = Reply()
          r.text = "Plan ready"
          r.finish = "stop"
          return r
        raise LLMError("HTTP 503 persistent outage")

      async def aclose(self) -> None:
        pass

    sess_err = FakeSession(
        instruction="Design steel truss and write submission.zip." + ("x" * 400),
    )
    sess_err.files["/app/task.md"] = b"design"
    sess_err.final_message = "Checkpoint v1 written to /app/output/submission.zip."
    orch_err = AegisOrchestrator(sess_err, cfg, llm=_CrashSolveLLM())  # type: ignore[arg-type]
    out = await orch_err.run()
    assert "submission.zip" in out

    # 4b. 3-turn effort step-down persistence & dollar-weighted cost watchdog
    seen_efforts: list[str | None] = []

    class _StepdownLLM:
      api_style = "openai"
      context_window = 1_048_576
      output_ceiling = 65_536
      max_output = 65_536
      last_prompt_tokens = 1000

      def __init__(self) -> None:
        self.telemetry = TokenTelemetry(cfg.spec)
        self.turn = 0

      async def complete(self, **kw: Any) -> Reply:
        phase = kw.get("phase")
        if phase == "intake":
          r = Reply()
          r.text = "Plan"
          r.finish = "stop"
          return r
        if phase == "solve-wrapup":
          r = Reply()
          r.text = "Wrapped up cleanly on cost budget."
          r.finish = "stop"
          return r
        seen_efforts.append(kw.get("effort"))
        self.turn += 1
        r = Reply()
        if self.turn == 1:
          # Thinking-only length exhaustion -> step down high -> medium for 3 turns!
          r.finish = "length"
          return r
        if self.turn <= 5:
          r.add_call_delta({
              "index": 0,
              "id": f"c_{self.turn}",
              "function": {"name": "list_files", "arguments": "{}"},
          })
          r.finalize_calls(self.turn)
          r.finish = "tool_calls"
          if self.turn == 5:
            # Push telemetry over hard_cost_usd ($1.00): 100k output * $15/M = $1.50
            self.telemetry.record("solve", input_tokens=10_000, output_tokens=100_000)
          return r
        r.text = "Done"
        r.finish = "stop"
        return r

      async def aclose(self) -> None:
        pass

    sess_sd = FakeSession(
        instruction="Design cooling plant and write submission.zip." + ("x" * 400),
    )
    sess_sd.files["/app/task.md"] = b"cooling"
    orch_sd = AegisOrchestrator(sess_sd, cfg, llm=_StepdownLLM())  # type: ignore[arg-type]
    out_sd = await orch_sd.run()
    # Turn 1: high (exhausted) -> Turns 2,3,4 held at medium (3 turns!) -> Turn 5 restored to high!
    assert seen_efforts[:5] == ["high", "medium", "medium", "medium", "high"]
    assert "Wrapped up cleanly" in out_sd

    # 4c. Truncated multi-call batch (finish == "length" + 1 malformed call) aborts ALL writes!
    class _TruncatedBatchLLM:
      api_style = "openai"
      context_window = 1_048_576
      output_ceiling = 65_536
      max_output = 65_536
      last_prompt_tokens = 100
      telemetry = TokenTelemetry(cfg.spec)
      calls = 0

      async def complete(self, **kw: Any) -> Reply:
        if kw.get("phase") == "intake":
          r = Reply()
          r.text = "Plan"
          r.finish = "stop"
          return r
        self.calls += 1
        r = Reply()
        if self.calls == 1:
          r.add_call_delta({
              "index": 0,
              "id": "c_ok",
              "function": {"name": "write_file", "arguments": '{"path":"/app/out.txt","content":"PARTIAL"}'},
          })
          r.add_call_delta({
              "index": 1,
              "id": "c_bad",
              "function": {"name": "write_file", "arguments": '{"path":"/app/out2.txt","content":"TRUNC'},
          })
          r.finalize_calls(1)
          r.finish = "length"
          return r
        r.text = "Aborted safely."
        r.finish = "stop"
        return r

      async def aclose(self) -> None:
        pass

    sess_tb = FakeSession(
        instruction="Design beam and write /app/out.txt " + ("z" * 400),
    )
    orch_tb = AegisOrchestrator(sess_tb, cfg, llm=_TruncatedBatchLLM())  # type: ignore[arg-type]
    await orch_tb.run()
    # Neither write_file should have executed during the truncated batch!
    assert "/app/out.txt" not in sess_tb.files

    # 4d. Pre-fix rollback triggers when Fix R1 deletes/empties/corrupts a zip & cleans bak!
    # Also verify fresh phase resets stale llm.last_prompt_tokens = 0!
    sess_rb = FakeSession(instruction="x" * 500)
    seen_prompt_tok_on_fresh: list[int] = []

    class _FreshResetLLM(_TruncatedBatchLLM):
      async def complete(self, **kw: Any) -> Reply:
        seen_prompt_tok_on_fresh.append(self.last_prompt_tokens)
        r = Reply()
        r.text = "PASS"
        r.finish = "stop"
        return r

    llm_fresh = _FreshResetLLM()
    llm_fresh.last_prompt_tokens = 195_000
    orch_fresh = AegisOrchestrator(sess_rb, cfg, llm=llm_fresh)  # type: ignore[arg-type]
    await orch_fresh._run_loop(
        messages=[{"role": "system", "content": "v"}, {"role": "user", "content": "audit"}],
        tools=[],
        phase="verify-r1",
        effort="xhigh",
        read_only=True,
        stop_at_remaining=60.0,
        max_turns=2,
    )
    assert seen_prompt_tok_on_fresh == [0]

    seen_rb_cmds: list[str] = []

    async def _rb_exec(cmd: str, timeout_sec: int = 120) -> dict[str, Any]:
      seen_rb_cmds.append(cmd)
      if "missing_or_empty" in cmd:
        return {"exit_code": 0, "output": '{"rolled_back": true, "missing_or_empty": ["output/submission.zip"]}', "truncated": False, "timed_out": False}
      return {"exit_code": 0, "output": '{"bak": "/tmp/.aegis_prefix_bak_r1", "files": {"output/submission.zip": 1234}}', "truncated": False, "timed_out": False}
    sess_rb.exec = _rb_exec  # type: ignore[method-assign]
    orch_rb = AegisOrchestrator(sess_rb, cfg, llm=_TruncatedBatchLLM())  # type: ignore[arg-type]
    snap = await orch_rb._snapshot_deliverables(1, set())
    assert snap["files"] == {"output/submission.zip": 1234}
    assert await orch_rb._verify_or_rollback_fix(1, snap) is True
    assert any("zipfile.is_zipfile" in c and "shutil.rmtree(bak" in c for c in seen_rb_cmds)
    assert any("ROLLBACK triggered" in lg for lg in sess_rb.logs)

  asyncio.run(_run())


# ---------------------------------------------------------------------------
# AEGIS-PLE v3.1 regression tests (Batch A1 forensics, board #302 / #304)
# ---------------------------------------------------------------------------

V31_MEP_PASS = (
    "PASS\n\n"
    "### Independent Peer-Review Verification Summary (`hall_seed000_d000`)\n\n"
    "All `[CRITICAL G-GATE]` checks were independently verified against "
    "`output/solution.py`, `output/model.ifc`, `output/reconciliation.json`, and all "
    "seven input PNG drawing sheets (`A-101`, `A-301`, `A-601`, `A-602`, `E-101`, "
    "`F-101`, `M-101`):\n\n"
    "- **Schema & Modelling Contract (G0)**: **PASS** \u2014 `audit_ifc` reports 0 EXPRESS schema errors.\n"
    "- **Clash (G3)**: **PASS** \u2014 0 hard clashes; zero defects found.\n"
)
V31_SEISMIC_PASS = (
    "PASS\n\n"
    "Independent adversarial peer review of `/filesystem/pkg/output/submission.zip` "
    "confirmed all `[CRITICAL G-GATE]` structural, protocol, geometric, cost, and "
    "constraint-register requirements:\n\n"
    "1. **Deterministic Deliverable & Schema Audits**:\n"
    "   - `audit_zip`: PASS \u2014 5/5 required root files (`design_record.json`, `diaphragm_plan.dxf`).\n"
    "   - `audit_xlsx`: PASS \u2014 no formula errors.\n"
)
V31_ROOF_FAIL = (
    "The submission passes archive integrity, schema, DXF layer/entity reconciliation, "
    "BOM arithmetic, and all structural hard gates under the baseline FE model, **but "
    "FAILS peer review due to `[CRITICAL G-GATE]` wrong-clause citations and missing "
    "verbatim constants in `constraint_register.xlsx`**:\n\n"
    "1. **[CRITICAL G-GATE]** Register row CRIT-12 cites EOR-DC-RD-01 \u00a75.1 instead of \u00a76.2.\n"
    "2. **[CRITICAL G-GATE]** Missing verbatim constant row for GCp = -3.2 in the register.\n"
)
V31_COOLING_FAIL = (
    "The peer-review audit of `/filesystem/pkg/output/submission.zip` identified genuine "
    "**`[CRITICAL G-GATE]`** defects in `flush_plan.csv`, `constraint_register.csv`, and "
    "cross-file reconciliation that must be corrected before final sign-off."
)


def _v31_last_user_text(msgs: list[dict[str, Any]]) -> str:
  for m in reversed(msgs):
    if m.get("role") == "user":
      c = m.get("content")
      return c if isinstance(c, str) else json.dumps(c)
  return ""


def test_v31_markdown_safe_verdict_parser_and_scope_classifier() -> None:
  from aegis.orchestrator import _classify_fix_scope, _has_explicit_verdict

  # 1. Exact Batch A1 false-fail strings (mep-routing & seismic) now PASS.
  assert _is_pass_verdict(V31_MEP_PASS) is True
  assert _is_pass_verdict(V31_SEISMIC_PASS) is True
  assert _is_pass_verdict(
      "PASS\n\nAll `[CRITICAL G-GATE]` checks were independently verified."
  ) is True
  assert _is_pass_verdict("**VERDICT:** PASS\n**SCOPE:** NONE\n**DEFECTS:**\n- none") is True
  assert _is_pass_verdict("### Verdict: PASS\nSCOPE: NONE\nDEFECTS: none") is True
  assert _is_pass_verdict("PASS", hit_deadline=True) is True

  # 2. Real FAIL strings still fail (no false pass).
  assert _is_pass_verdict(V31_ROOF_FAIL) is False
  assert _is_pass_verdict(V31_COOLING_FAIL) is False
  assert _is_pass_verdict("VERDICT: FAIL\nSCOPE: FULL\nDEFECTS:\n- [CRITICAL G-GATE] x") is False
  assert _is_pass_verdict("PASS\nVERDICT: FAIL\nSCOPE: FULL") is False
  assert _is_pass_verdict(
      "PASS\n\n### Defects\n- **[CRITICAL G-GATE]** water use 12,609 kgal > 12,600 kgal cap"
  ) is False
  assert _is_pass_verdict("PASS\n- **Clash (G3)**: **FAIL** \u2014 2 hard clashes") is False
  assert _is_pass_verdict("FAIL\n- register incomplete") is False
  assert _is_pass_verdict("Looks fine overall.") is False

  # 3. Explicit-verdict detection (drives the forced wrap-up)
  assert _has_explicit_verdict(V31_MEP_PASS) is True
  assert _has_explicit_verdict("**VERDICT: FAIL**\nSCOPE: FULL") is True
  assert _has_explicit_verdict(
      "The engineering analysis, independent solver verification and all gates were reviewed"
  ) is False
  assert _has_explicit_verdict("") is False

  # 4. Scope classifier: explicit SCOPE, safety override, and fallback.
  reg_only = (
      "VERDICT: FAIL\nSCOPE: REGISTER_ONLY\nDEFECTS:\n"
      "- [CRITICAL G-GATE] constraint_register.xlsx is missing atomic rows for SDC-02 \u00a76"
      " (Fp = 0.4\u00b7S_DS\u00b7ka\u00b7Ie\u00b7Wp) and the PROC-114 capital cap.\n"
      "- [CRITICAL G-GATE] Row CRIT-07 cites the wrong clause (\u00a75.2 instead of \u00a76.2.3).\n"
  )
  assert _classify_fix_scope(reg_only) == "register_only"
  assert _classify_fix_scope("**SCOPE:** `REGISTER_ONLY`\n- register row R17 missing") == "register_only"
  # Declared REGISTER_ONLY but a hard-cap exceedance -> safety override to FULL
  assert _classify_fix_scope(
      "VERDICT: FAIL\nSCOPE: REGISTER_ONLY\nDEFECTS:\n"
      "- [CRITICAL G-GATE] ANNEX water use 12,609 kgal exceeds the 12,600 kgal hard allocation cap.\n"
  ) == "full"
  assert _classify_fix_scope("VERDICT: FAIL\nSCOPE: FULL\n- register row missing") == "full"
  # Fallback without SCOPE line: register/citation-only defects -> register_only
  assert _classify_fix_scope(V31_ROOF_FAIL) == "register_only"
  # Fallback: any design/geometry defect -> full
  assert _classify_fix_scope(
      "1. [CRITICAL G-GATE] Duct CT-1 clashes with column C3 (12 mm penetration).\n"
      "2. [CRITICAL G-GATE] Register row R4 cites the wrong clause.\n"
  ) == "full"
  # No identifiable defect lines -> conservative full
  assert _classify_fix_scope("Some unstructured prose without bullets.") == "full"


def test_v31_prompts_config_hard_caps_bands_and_register_scope() -> None:
  from aegis.orchestrator import FORCED_VERDICT_PROMPT, REGISTER_FIX_PROMPT

  for token in ("VERDICT: PASS | FAIL", "SCOPE: NONE | REGISTER_ONLY | FULL", "DEFECTS:"):
    assert token in VERIFIER_SYSTEM_PROMPT
    assert token in FORCED_VERDICT_PROMPT
  assert "NEVER reject or trigger a fix round solely for cosmetic" in VERIFIER_SYSTEM_PROMPT
  # Hard caps, single-band rule & transcription integrity in Solve + Verifier
  assert "99.5%" in WORKER_SYSTEM_PROMPT and "0.01%" in WORKER_SYSTEM_PROMPT
  assert "ONE governing allowed band" in WORKER_SYSTEM_PROMPT
  assert "transcribed metadata" in WORKER_SYSTEM_PROMPT
  assert "Hard-Cap Check" in VERIFIER_SYSTEM_PROMPT and "0.5%" in VERIFIER_SYSTEM_PROMPT
  assert "Single-Band Rule" in VERIFIER_SYSTEM_PROMPT
  assert "Transcription Integrity" in VERIFIER_SYSTEM_PROMPT
  for prompt in (WORKER_SYSTEM_PROMPT, VERIFIER_SYSTEM_PROMPT, REGISTER_FIX_PROMPT):
    for key in (
        "uncovered_docs",
        "citation_mismatches",
        "secondary_cross_ref",
        "uncovered_ifc_psets",
        "advisory_uncited_candidates",
        "selective checklist",
        "primary governing workspace document",
    ):
      assert key in prompt, f"{key!r} missing from prompt"
    assert "resolve every `uncited_clause_requirements`" not in prompt
  assert "after ANY fix round" in WORKER_SYSTEM_PROMPT
  # Tier-1 discrete sizing policy preserved (no over-conservatism regression)
  assert "DCR <= 1.00" in WORKER_SYSTEM_PROMPT
  # Register-scoped fix prompt directives
  reg = REGISTER_FIX_PROMPT.format(round_idx=1, verdict="- register row R17 missing", max_turns=12)
  assert "Do NOT re-run design optimization" in reg
  assert "audit_constraint_register" in reg and "audit_tables_reconcile" in reg
  assert "at most 12 tool turns" in reg

  cfg_def = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon"})
  assert cfg_def.max_register_fix_turns == 12
  cfg_env = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon", "AEGIS_MAX_REGISTER_FIX_TURNS": "7"})
  assert cfg_env.max_register_fix_turns == 7
  from aegis.config import select_effort as _sel

  assert _sel(cfg_def.spec, "verdict", cfg_def) == "high"


def _v31_make_llm(cfg: HarnessConfig, calls: list[dict[str, Any]], *, verify_mode: str, forced_text: str = "") -> Any:
  class _V31LLM:
    api_style = "openai"
    context_window = 1_048_576
    output_ceiling = 65_536
    max_output = 65_536
    last_prompt_tokens = 0

    def __init__(self) -> None:
      self.telemetry = TokenTelemetry(cfg.spec)
      self.solve_turn = 0

    async def complete(self, **kw: Any) -> Reply:
      phase = str(kw.get("phase"))
      calls.append({
          "phase": phase,
          "effort": kw.get("effort"),
          "tool_choice": kw.get("tool_choice"),
          "last_user": _v31_last_user_text(kw["messages"]),
      })
      r = Reply()

      def _tool(name: str = "list_files", args: str = "{}") -> Reply:
        r.add_call_delta({
            "index": 0,
            "id": f"{phase}_{len(calls)}",
            "function": {"name": name, "arguments": args},
        })
        r.finalize_calls(len(calls))
        r.finish = "tool_calls"
        return r

      if phase == "intake":
        r.text, r.finish = "Plan", "stop"
        return r
      if phase == "solve":
        self.solve_turn += 1
        if self.solve_turn == 1:
          return _tool(
              "write_file",
              json.dumps({"path": "/app/output/constraint_register.csv", "content": "id,clause\nR1,6.2\n"}),
          )
        r.text, r.finish = "Solved: /app/output/constraint_register.csv", "stop"
        return r
      if phase == "verify-r1":
        if verify_mode == "cap":
          return _tool()
        r.text, r.finish = V31_SEISMIC_PASS, "stop"
        return r
      if phase == "verify-r1-wrapup":
        r.text, r.finish = "", "stop"
        return r
      if phase == "verify-r1-verdict":
        r.text, r.finish = forced_text, "stop"
        return r
      if phase.startswith("fix-r1") and not phase.endswith("wrapup"):
        return _tool()
      r.text, r.finish = f"Wrapped {phase}", "stop"
      return r

    async def aclose(self) -> None:
      pass

  return _V31LLM()


def test_v31_forced_verifier_verdict_and_register_scoped_fix_round() -> None:
  async def _run() -> None:
    instr = "Design roof deck and write constraint register + submission.zip. " + ("spec " * 120)

    # A. Verifier caps out with an EMPTY wrap-up -> forced structured verdict
    # (tool-less, high effort) -> REGISTER_ONLY -> bounded register-scoped fix.
    cfg = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon", "MODEL_BASE_URL": "http://mock/v1"})
    calls: list[dict[str, Any]] = []
    reg_verdict = (
        "VERDICT: FAIL\nSCOPE: REGISTER_ONLY\nDEFECTS:\n"
        "- [CRITICAL G-GATE] constraint_register.csv is missing atomic row for clause \u00a76.2.1 (GCp = -3.2).\n"
    )
    sess = FakeSession(instruction=instr, time_left_sec=3600.0)
    orch = AegisOrchestrator(sess, cfg, llm=_v31_make_llm(cfg, calls, verify_mode="cap", forced_text=reg_verdict))  # type: ignore[arg-type]
    await orch.run()
    phases = [c["phase"] for c in calls]
    assert phases.count("verify-r1") == MAX_VERIFIER_TURNS
    assert "verify-r1-wrapup" in phases
    forced = [c for c in calls if c["phase"] == "verify-r1-verdict"]
    assert len(forced) == 1
    assert forced[0]["tool_choice"] == "none" and forced[0]["effort"] == "high"
    assert "[FORCED VERDICT]" in forced[0]["last_user"]
    fix_calls = [c for c in calls if c["phase"] == "fix-r1-register"]
    assert len(fix_calls) == cfg.max_register_fix_turns == 12
    assert "SCOPE: REGISTER_ONLY" in fix_calls[0]["last_user"]
    assert "Do NOT re-run design optimization" in fix_calls[0]["last_user"]
    assert "fix-r1" not in phases
    assert any("scope=register_only" in lg for lg in sess.logs)

    # B. Forced verdict reports a hard-cap exceedance under REGISTER_ONLY -> FULL fix.
    cfg_b = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock/v1",
        "AEGIS_MAX_FIX_TURNS": "5",
    })
    calls_b: list[dict[str, Any]] = []
    full_verdict = (
        "VERDICT: FAIL\nSCOPE: REGISTER_ONLY\nDEFECTS:\n"
        "- [CRITICAL G-GATE] annual water use 12,609 kgal exceeds the 12,600 kgal hard allocation cap.\n"
    )
    sess_b = FakeSession(instruction=instr, time_left_sec=3600.0)
    orch_b = AegisOrchestrator(sess_b, cfg_b, llm=_v31_make_llm(cfg_b, calls_b, verify_mode="cap", forced_text=full_verdict))  # type: ignore[arg-type]
    await orch_b.run()
    phases_b = [c["phase"] for c in calls_b]
    assert phases_b.count("fix-r1") == 5
    assert "fix-r1-register" not in phases_b
    assert any("scope=full" in lg for lg in sess_b.logs)

    # C. Forced verdict still empty -> review stops with explicit log (never silent).
    calls_c: list[dict[str, Any]] = []
    sess_c = FakeSession(instruction=instr, time_left_sec=3600.0)
    orch_c = AegisOrchestrator(sess_c, cfg, llm=_v31_make_llm(cfg, calls_c, verify_mode="cap", forced_text=""))  # type: ignore[arg-type]
    await orch_c.run()
    phases_c = [c["phase"] for c in calls_c]
    assert "verify-r1-verdict" in phases_c
    assert not any(p.startswith("fix-r1") for p in phases_c)
    assert any("even after forced wrap-up" in lg for lg in sess_c.logs)

    # D. Natural explicit PASS (exact seismic text) -> no forced verdict, no fix round.
    calls_d: list[dict[str, Any]] = []
    sess_d = FakeSession(instruction=instr, time_left_sec=3600.0)
    orch_d = AegisOrchestrator(sess_d, cfg, llm=_v31_make_llm(cfg, calls_d, verify_mode="pass"))  # type: ignore[arg-type]
    await orch_d.run()
    phases_d = [c["phase"] for c in calls_d]
    assert "verify-r1" in phases_d
    assert "verify-r1-verdict" not in phases_d
    assert not any(p.startswith("fix-r1") for p in phases_d)
    assert any("verifier round 1 PASSED" in lg for lg in sess_d.logs)

  asyncio.run(_run())


# ---------------------------------------------------------------------------
# AEGIS-PLE v3.2 regression tests (Batch A2 forensics, board #344 / #345)
# ---------------------------------------------------------------------------


def test_v32_stream_stall_retry_cap_effort_stepdown_and_wire_accounting() -> None:
  import aegis
  from aegis.llm_client import MAX_STREAM_STALL_RETRIES, StreamCut

  assert aegis.__version__ == "3.2.0"
  assert MAX_STREAM_STALL_RETRIES == 2

  # Default Pareto cost thresholds ($14 soft / $20 hard) + env overrides
  cfg_def = HarnessConfig.from_env({"MODEL_NAME": "gemini-4-neon"})
  assert cfg_def.solve_soft_cost_usd == 14.0
  assert cfg_def.solve_hard_cost_usd == 20.0
  cfg_env = HarnessConfig.from_env({
      "MODEL_NAME": "gemini-4-neon",
      "AEGIS_COST_SOFT_USD": "9.5",
      "AEGIS_COST_HARD_USD": "15.0",
  })
  assert cfg_env.solve_soft_cost_usd == 9.5
  assert cfg_env.solve_hard_cost_usd == 15.0

  async def _run() -> None:
    # 1. Consecutive stream stalls cap at 2 retries (3 total calls), step down
    # reasoning_effort (xhigh -> high -> medium), AND record aborted wire tokens!
    seen_efforts: list[str | None] = []

    class _StallingStream(httpx.AsyncByteStream):
      def __init__(self, partial: bytes) -> None:
        self._partial = partial

      async def __aiter__(self):
        yield self._partial
        # Stall longer than stream_idle_stall_sec (0.04s) without another chunk!
        await asyncio.sleep(0.25)

      async def aclose(self) -> None:
        pass

    def stall_handler(request: httpx.Request) -> httpx.Response:
      body = json.loads(request.content.decode())
      seen_efforts.append(body.get("reasoning_effort"))
      partial = (
          'data: {"choices":[{"delta":{"content":"' + ("Z" * 800) + '"},'
          '"finish_reason":null}]}\n\n'
      ).encode()
      return httpx.Response(
          200,
          headers={"content-type": "text/event-stream"},
          stream=_StallingStream(partial),
      )

    cfg = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock.local/v1",
    })
    sess = FakeSession()
    llm = LLMClient(
        cfg,
        transport=httpx.MockTransport(stall_handler),
        retry_waits=(0.01, 0.01, 0.01, 0.01, 0.01),
        stream_idle_stall_sec=0.04,
    )
    try:
      try:
        await llm.complete(
            messages=[{"role": "user", "content": "Analyze " + ("A" * 4000)}],
            tools=None,
            session=sess,
            phase="fix-r1",
            effort="xhigh",
        )
        raise AssertionError("expected StreamCut after 2 stall retries")
      except StreamCut as exc:
        assert exc.stalled is True
        assert "stalled" in str(exc).lower()
    finally:
      await llm.aclose()

    # 1 initial + 2 retries = 3 attempts (NOT 6!), with effort stepped down each retry!
    assert seen_efforts == ["xhigh", "high", "medium"]
    # Telemetry recorded estimated aborted wire tokens for all 3 attempts (~1000+ in, ~200+ out each)!
    assert llm.telemetry.total.calls == 3
    assert llm.telemetry.total.input_tokens >= 2500
    assert llm.telemetry.total.output_tokens >= 500
    assert llm.telemetry.estimated_cost_usd() > 0
    assert any("recorded estimated aborted wire usage" in lg for lg in sess.logs)

    # 2. elapsed_retry >= max_retry_total_sec is checked on EVERY retry iteration
    # (stops before exhausting all 5 RETRY_WAITS!)
    hits_429 = {"n": 0}

    def slow_429_handler(_req: httpx.Request) -> httpx.Response:
      hits_429["n"] += 1
      return httpx.Response(429, text="rate limited")

    llm_cap = LLMClient(
        cfg,
        transport=httpx.MockTransport(slow_429_handler),
        retry_waits=(0.05, 0.05, 0.05, 0.05, 0.05),
        max_retry_total_sec=0.04,
    )
    try:
      try:
        await llm_cap.complete(
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            session=FakeSession(),
            phase="solve",
        )
        raise AssertionError("expected 429 HTTPStatusError")
      except Exception:
        pass
    finally:
      await llm_cap.aclose()
    # First retry sleeps 0.05s > 0.04s ceiling -> aborts on attempt 2 (NOT attempt 6!)
    assert hits_429["n"] == 2

  asyncio.run(_run())


def test_v32_fix_round_cost_watchdog_deadline_nudge_and_pack_rescue() -> None:
  async def _run() -> None:
    instr = (
        "Compile division specifications and package all files into "
        "output/submission.zip. " + ("spec detail " * 80)
    )

    # A. hard_cost_usd is enforced INSIDE fix-r1 (stops immediately when budget reached!)
    cfg_cost = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock/v1",
        "AEGIS_COST_SOFT_USD": "0.50",
        "AEGIS_COST_HARD_USD": "1.00",
        "AEGIS_MAX_FIX_TURNS": "20",
    })
    fix_turns_seen = {"n": 0}

    class _FixCostLLM:
      api_style = "openai"
      context_window = 1_048_576
      output_ceiling = 65_536
      max_output = 65_536
      last_prompt_tokens = 0

      def __init__(self) -> None:
        self.telemetry = TokenTelemetry(cfg_cost.spec)
        self.solve_n = 0

      async def complete(self, **kw: Any) -> Reply:
        phase = str(kw.get("phase"))
        r = Reply()
        if phase == "intake":
          r.text, r.finish = "Plan", "stop"
          return r
        if phase == "solve":
          self.solve_n += 1
          if self.solve_n == 1:
            r.add_call_delta({
                "index": 0,
                "id": "s1",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps(
                        {"path": "/app/output/submission.zip", "content": "PKv1"}
                    ),
                },
            })
            r.finalize_calls(1)
            r.finish = "tool_calls"
            return r
          r.text, r.finish = "Wrote output/submission.zip", "stop"
          return r
        if phase == "verify-r1":
          r.text = "VERDICT: FAIL\nSCOPE: FULL\nDEFECTS:\n- [CRITICAL G-GATE] Missing section 2."
          r.finish = "stop"
          return r
        if phase == "fix-r1":
          fix_turns_seen["n"] += 1
          # Push telemetry past $1.00 hard cap on turn 2 of fix-r1!
          if fix_turns_seen["n"] == 2:
            self.telemetry.record("fix-r1", input_tokens=10_000, output_tokens=100_000)
          r.add_call_delta({
              "index": 0,
              "id": f"f_{fix_turns_seen['n']}",
              "function": {"name": "list_files", "arguments": "{}"},
          })
          r.finalize_calls(fix_turns_seen["n"])
          r.finish = "tool_calls"
          return r
        r.text, r.finish = f"Wrapped {phase}", "stop"
        return r

      async def aclose(self) -> None:
        pass

    sess_cost = FakeSession(instruction=instr, time_left_sec=3600.0)
    orch_cost = AegisOrchestrator(sess_cost, cfg_cost, llm=_FixCostLLM())  # type: ignore[arg-type]
    await orch_cost.run()
    assert fix_turns_seen["n"] == 2  # halted by hard_cost_usd inside fix-r1, NOT 20!
    assert any("fix-r1]: estimated cost" in lg and "reached hard cap" in lg for lg in sess_cost.logs)

    # B. Zero-Deliverable Packaging Deadline Guard (<=5 turns left) AND fix-r1-pack
    # emergency rescue when fix-r1 hits turn cap with 0 files in output/!
    cfg_pack = HarnessConfig.from_env({
        "MODEL_NAME": "gemini-4-neon",
        "MODEL_BASE_URL": "http://mock/v1",
        "AEGIS_COST_SOFT_USD": "14.0",
        "AEGIS_COST_HARD_USD": "20.0",
        "AEGIS_MAX_FIX_TURNS": "8",
    })
    pack_calls: list[dict[str, Any]] = []

    class _ZeroDelivLLM:
      api_style = "openai"
      context_window = 1_048_576
      output_ceiling = 65_536
      max_output = 65_536
      last_prompt_tokens = 0

      def __init__(self) -> None:
        self.telemetry = TokenTelemetry(cfg_pack.spec)
        self.solve_n = 0
        self.pack_n = 0

      async def complete(self, **kw: Any) -> Reply:
        phase = str(kw.get("phase"))
        pack_calls.append({
            "phase": phase,
            "last_user": _v31_last_user_text(kw["messages"]),
            "all_text": " ".join(
                str(m.get("content") or "") for m in kw["messages"][-3:]
            ),
        })
        r = Reply()
        if phase == "intake":
          r.text, r.finish = "Plan", "stop"
          return r
        if phase == "solve":
          self.solve_n += 1
          # Writes only to /tmp/ (scratch), never to output/!
          if self.solve_n == 1:
            r.add_call_delta({
                "index": 0,
                "id": "tmp1",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps(
                        {"path": "/tmp/draft_spec.docx", "content": "DRAFT"}
                    ),
                },
            })
            r.finalize_calls(1)
            r.finish = "tool_calls"
            return r
          r.text, r.finish = "Drafted specs in /tmp/.", "stop"
          return r
        if phase == "verify-r1":
          r.text = "VERDICT: FAIL\nSCOPE: FULL\nDEFECTS:\n- [CRITICAL G-GATE] Missing output/submission.zip."
          r.finish = "stop"
          return r
        if phase == "fix-r1":
          # Keeps working on /tmp/ until hitting 8/8 turn cap!
          r.add_call_delta({
              "index": 0,
              "id": f"fx_{len(pack_calls)}",
              "function": {"name": "list_files", "arguments": "{}"},
          })
          r.finalize_calls(len(pack_calls))
          r.finish = "tool_calls"
          return r
        if phase == "fix-r1-pack":
          self.pack_n += 1
          if self.pack_n == 1:
            r.add_call_delta({
                "index": 0,
                "id": "pk1",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps(
                        {"path": "/app/output/submission.zip", "content": "PK_RESCUED"}
                    ),
                },
            })
            r.finalize_calls(1)
            r.finish = "tool_calls"
            return r
          r.text, r.finish = "Rescued and packaged /app/output/submission.zip.", "stop"
          return r
        r.text, r.finish = f"Wrapped {phase}", "stop"
        return r

      async def aclose(self) -> None:
        pass

    sess_pack = FakeSession(instruction=instr, time_left_sec=3600.0)
    orch_pack = AegisOrchestrator(sess_pack, cfg_pack, llm=_ZeroDelivLLM())  # type: ignore[arg-type]
    final_msg = await orch_pack.run()

    # 1. 5-turn zero-deliverable packaging deadline fired inside fix-r1!
    assert any(
        "DELIVERABLE PACKAGING DEADLINE — 5 TURNS LEFT" in c["all_text"]
        for c in pack_calls
        if c["phase"] == "fix-r1"
    )
    # 2. Emergency fix-r1-pack rescue launched after fix-r1 hit 8/8 with 0 output files!
    rescue_calls = [c for c in pack_calls if c["phase"] == "fix-r1-pack"]
    assert len(rescue_calls) == 2
    assert "EMERGENCY PACKAGING RESCUE" in rescue_calls[0]["last_user"]
    # 3. Deliverable successfully packaged & final summary updated!
    assert sess_pack.files.get("/app/output/submission.zip") == b"PK_RESCUED"
    assert "Rescued and packaged" in final_msg

  asyncio.run(_run())
