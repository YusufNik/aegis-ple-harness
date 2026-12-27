"""Model quirk table, dynamic effort routing, ablation flags, and cost telemetry."""

from __future__ import annotations

import dataclasses
import os
from typing import Any


@dataclasses.dataclass(frozen=True)
class ModelSpec:
  """Capabilities, API quirks, and reference pricing for a model."""

  canonical_id: str
  family: str  # "gemini" | "claude" | "openai" | "glm" | "gemma" | "llama" | "unknown"
  context_window: int
  max_output_tokens: int
  default_compact_at: int
  effort_levels: tuple[str, ...]
  default_effort: str | None
  forbid_thinking_budget: bool = False
  preserve_thought_signature: bool = False
  uses_cache_control: bool = False
  preserve_thinking_blocks: bool = False
  forbid_vertex_claude_params: bool = False
  no_mid_convo_effort_change: bool = False
  use_responses_api: bool = False
  input_price_per_m: float = 0.0
  cached_input_price_per_m: float = 0.0
  output_price_per_m: float = 0.0


MODEL_SPECS: dict[str, ModelSpec] = {
    "gemini-4-neon": ModelSpec(
        canonical_id="gemini-4-neon",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="xhigh",
        forbid_thinking_budget=True,
        preserve_thought_signature=True,
        input_price_per_m=3.00,
        cached_input_price_per_m=0.15,
        output_price_per_m=15.00,
    ),
    "gemini-helium": ModelSpec(
        canonical_id="gemini-helium",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("minimal", "low", "medium", "high", "xhigh"),
        default_effort="xhigh",
        forbid_thinking_budget=True,
        preserve_thought_signature=True,
        input_price_per_m=1.50,
        cached_input_price_per_m=0.15,
        output_price_per_m=7.50,
    ),
    "gemini-4-carbon": ModelSpec(
        canonical_id="gemini-4-carbon",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "medium", "high"),
        default_effort="high",
        forbid_thinking_budget=True,
        preserve_thought_signature=True,
        input_price_per_m=4.00,
        cached_input_price_per_m=0.20,
        output_price_per_m=20.00,
    ),
    "gemini-4-argon": ModelSpec(
        canonical_id="gemini-4-argon",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "medium", "high"),
        default_effort="high",
        forbid_thinking_budget=True,
        preserve_thought_signature=True,
        input_price_per_m=4.00,
        cached_input_price_per_m=0.20,
        output_price_per_m=20.00,
    ),
    "gemini-4-hydrogen": ModelSpec(
        canonical_id="gemini-4-hydrogen",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="xhigh",
        forbid_thinking_budget=True,
        preserve_thought_signature=True,
        input_price_per_m=1.50,
        cached_input_price_per_m=0.075,
        output_price_per_m=7.50,
    ),
    "gemini-3.8-flash": ModelSpec(
        canonical_id="gemini-3.8-flash",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "medium", "high"),
        default_effort="high",
        forbid_thinking_budget=False,
        preserve_thought_signature=True,
        input_price_per_m=1.50,
        cached_input_price_per_m=0.15,
        output_price_per_m=7.50,
    ),
    "gemini-3.1-pro-preview": ModelSpec(
        canonical_id="gemini-3.1-pro-preview",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "high"),
        default_effort="high",
        forbid_thinking_budget=False,
        preserve_thought_signature=True,
        input_price_per_m=2.00,
        cached_input_price_per_m=0.20,
        output_price_per_m=12.00,
    ),
    "claude-opus-5-5": ModelSpec(
        canonical_id="claude-opus-5-5",
        family="claude",
        context_window=1_000_000,
        max_output_tokens=32_000,
        default_compact_at=160_000,
        effort_levels=("low", "medium", "high", "max"),
        default_effort="max",
        uses_cache_control=True,
        preserve_thinking_blocks=True,
        forbid_vertex_claude_params=True,
        no_mid_convo_effort_change=True,
        input_price_per_m=4.00,
        cached_input_price_per_m=0.20,
        output_price_per_m=20.00,
    ),
    "claude-opus-5": ModelSpec(
        canonical_id="claude-opus-5",
        family="claude",
        context_window=1_000_000,
        max_output_tokens=32_000,
        default_compact_at=160_000,
        effort_levels=("low", "medium", "high", "max"),
        default_effort="max",
        uses_cache_control=True,
        preserve_thinking_blocks=True,
        forbid_vertex_claude_params=True,
        no_mid_convo_effort_change=True,
        input_price_per_m=4.00,
        cached_input_price_per_m=0.20,
        output_price_per_m=20.00,
    ),
    "gpt-6.3-astra": ModelSpec(
        canonical_id="gpt-6.3-astra",
        family="openai",
        use_responses_api=True,
        context_window=400_000,
        max_output_tokens=65_536,
        default_compact_at=200_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="high",
        input_price_per_m=3.00,
        cached_input_price_per_m=0.30,
        output_price_per_m=15.00,
    ),
    "gpt-5.5": ModelSpec(
        canonical_id="gpt-5.5",
        family="openai",
        use_responses_api=True,
        context_window=400_000,
        max_output_tokens=32_768,
        default_compact_at=180_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="high",
        input_price_per_m=2.50,
        cached_input_price_per_m=0.25,
        output_price_per_m=15.00,
    ),
    "gpt-5.4": ModelSpec(
        canonical_id="gpt-5.4",
        family="openai",
        use_responses_api=True,
        context_window=400_000,
        max_output_tokens=32_768,
        default_compact_at=180_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="high",
        input_price_per_m=2.50,
        cached_input_price_per_m=0.25,
        output_price_per_m=15.00,
    ),
    "gpt-5.4-mini": ModelSpec(
        canonical_id="gpt-5.4-mini",
        family="openai",
        use_responses_api=True,
        context_window=400_000,
        max_output_tokens=32_768,
        default_compact_at=180_000,
        effort_levels=("low", "medium", "high"),
        default_effort="high",
        input_price_per_m=0.75,
        cached_input_price_per_m=0.075,
        output_price_per_m=4.50,
    ),
    "gpt-oss-120b": ModelSpec(
        canonical_id="gpt-oss-120b",
        family="openai",
        context_window=131_072,
        max_output_tokens=32_000,
        default_compact_at=90_000,
        effort_levels=("low", "medium", "high"),
        default_effort="high",
        input_price_per_m=0.09,
        cached_input_price_per_m=0.09,
        output_price_per_m=0.36,
    ),
    "glm-5.2": ModelSpec(
        canonical_id="glm-5.2",
        family="glm",
        context_window=200_000,
        max_output_tokens=32_000,
        default_compact_at=140_000,
        effort_levels=("low", "medium", "high", "max"),
        default_effort="max",
    ),
    "gemma-4-26b": ModelSpec(
        canonical_id="gemma-4-26b",
        family="gemma",
        context_window=131_072,
        max_output_tokens=16_384,
        default_compact_at=90_000,
        effort_levels=(),
        default_effort=None,
    ),
    "llama-4-maverick": ModelSpec(
        canonical_id="llama-4-maverick",
        family="llama",
        context_window=131_072,
        max_output_tokens=16_384,
        default_compact_at=90_000,
        effort_levels=(),
        default_effort=None,
    ),
}


def normalize_model_id(model_name: str) -> str:
  """Strips provider prefixes and `-judge` suffix from a model identifier."""
  raw = (model_name or "").strip().lower()
  if "/" in raw:
    raw = raw.rsplit("/", 1)[-1]
  if raw.endswith("-judge"):
    raw = raw[:-6]
  return raw


def resolve_model_spec(model_name: str) -> ModelSpec:
  """Resolves `ModelSpec` for any competition or local model name."""
  norm = normalize_model_id(model_name)
  if norm in MODEL_SPECS:
    return MODEL_SPECS[norm]
  # Longest substring match (e.g., gemini-4-neon-001, claude-opus-5-5-2026...)
  for key in sorted(MODEL_SPECS, key=len, reverse=True):
    if key in norm:
      return MODEL_SPECS[key]
  if "claude" in norm:
    return ModelSpec(
        canonical_id=norm or "claude",
        family="claude",
        context_window=200_000,
        max_output_tokens=32_000,
        default_compact_at=150_000,
        effort_levels=("low", "medium", "high", "max"),
        default_effort="max",
        uses_cache_control=True,
        preserve_thinking_blocks=True,
        forbid_vertex_claude_params=True,
        no_mid_convo_effort_change=True,
        input_price_per_m=4.00,
        cached_input_price_per_m=0.20,
        output_price_per_m=20.00,
    )
  if "gemini-4" in norm or "helium" in norm:
    return ModelSpec(
        canonical_id=norm or "gemini-4",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="high",
        forbid_thinking_budget=True,
        preserve_thought_signature=True,
        input_price_per_m=3.00,
        cached_input_price_per_m=0.15,
        output_price_per_m=15.00,
    )
  if "gemini" in norm:
    return ModelSpec(
        canonical_id=norm or "gemini",
        family="gemini",
        context_window=1_048_576,
        max_output_tokens=65_536,
        default_compact_at=260_000,
        effort_levels=("low", "medium", "high"),
        default_effort="high",
        preserve_thought_signature=True,
        input_price_per_m=2.00,
        cached_input_price_per_m=0.20,
        output_price_per_m=12.00,
    )
  if norm.startswith(("gpt-6", "gpt-5.6")):
    return ModelSpec(
        canonical_id=norm,
        family="openai",
        use_responses_api=True,
        context_window=400_000,
        max_output_tokens=65_536,
        default_compact_at=200_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="high",
        input_price_per_m=3.00,
        cached_input_price_per_m=0.30,
        output_price_per_m=15.00,
    )
  if norm.startswith("gpt-5"):
    return ModelSpec(
        canonical_id=norm,
        family="openai",
        use_responses_api=True,
        context_window=400_000,
        max_output_tokens=32_768,
        default_compact_at=180_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        default_effort="high",
        input_price_per_m=2.50,
        cached_input_price_per_m=0.25,
        output_price_per_m=15.00,
    )
  return ModelSpec(
      canonical_id=norm or "unknown",
      family="unknown",
      context_window=200_000,
      max_output_tokens=32_000,
      default_compact_at=140_000,
      effort_levels=("low", "medium", "high"),
      default_effort="high",
  )


def _env_flag(name: str, default: bool = True) -> bool:
  raw = os.environ.get(name)
  if raw is None or not raw.strip():
    return default
  return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name: str, default: int) -> int:
  raw = os.environ.get(name)
  if raw is None or not raw.strip():
    return default
  try:
    return int(raw.strip())
  except ValueError:
    return default


def _env_float(name: str, default: float) -> float:
  raw = os.environ.get(name)
  if raw is None or not raw.strip():
    return default
  try:
    return float(raw.strip())
  except ValueError:
    return default


@dataclasses.dataclass
class HarnessConfig:
  """Runtime configuration loaded from environment variables."""

  model_name: str
  model_base_url: str
  model_api_key: str
  spec: ModelSpec
  api_style: str = "openai"  # "openai" | "anthropic"
  anthropic_base_url: str = ""
  anthropic_api_key: str = ""

  # Ablation flags (A0-A4 controlled experiments)
  enable_mcp_bootstrap: bool = True
  enable_eng_tools: bool = True
  enable_verifier: bool = True
  enable_effort_routing: bool = True

  # Budgets and thresholds
  max_output_tokens: int = 32_000
  compact_at_tokens: int = 160_000
  finish_margin_sec: float = 180.0
  max_fix_rounds: int = 1
  max_solve_turns: int = 160
  max_fix_turns: int = 40
  max_register_fix_turns: int = 12
  solve_soft_input_tokens: int = 20_000_000
  solve_hard_input_tokens: int = 28_000_000
  solve_soft_cost_usd: float = 14.0
  solve_hard_cost_usd: float = 20.0
  mcp_direct_max_tools: int = 64
  mcp_direct_max_bytes: int = 25_000
  reasoning_effort_override: str | None = None

  @classmethod
  def from_env(cls, env: dict[str, str] | None = None) -> HarnessConfig:
    """Constructs a `HarnessConfig` from environment variables."""
    source = os.environ if env is None else env

    def get(k: str, d: str = "") -> str:
      return source.get(k, d)

    def flag(k: str, d: bool = True) -> bool:
      raw = source.get(k)
      if raw is None or not raw.strip():
        return d
      return raw.strip().lower() not in ("0", "false", "no", "off")

    def get_int(k: str, d: int) -> int:
      raw = source.get(k)
      if raw is None or not raw.strip():
        return d
      try:
        return int(raw.strip())
      except ValueError:
        return d

    def get_float(k: str, d: float) -> float:
      raw = source.get(k)
      if raw is None or not raw.strip():
        return d
      try:
        return float(raw.strip())
      except ValueError:
        return d

    model_name = get("MODEL_NAME") or get("MODEL_API") or "gemini-4-neon"
    spec = resolve_model_spec(model_name)
    model_base_url = (
        get("MODEL_BASE_URL") or get("OPENAI_BASE_URL") or ""
    ).rstrip("/")
    model_api_key = get("MODEL_API_KEY") or get("OPENAI_API_KEY") or ""
    anthropic_base_url = get("ANTHROPIC_BASE_URL", "").rstrip("/")
    anthropic_api_key = get("ANTHROPIC_API_KEY", "")
    api_style = get("AEGIS_API_STYLE", "openai").strip().lower()
    if api_style not in ("openai", "anthropic"):
      api_style = "openai"

    override = get("REASONING_EFFORT").strip().lower() or None
    default_out = spec.max_output_tokens
    max_out = min(
        get_int("MAX_OUTPUT_TOKENS", default_out), spec.max_output_tokens
    )
    compact_at = get_int("COMPACT_AT_TOKENS", spec.default_compact_at)

    def get_cost(primary: str, legacy: str, default: float) -> float:
      if source.get(primary, "").strip():
        return get_float(primary, default)
      if source.get(legacy, "").strip():
        return get_float(legacy, default)
      return default

    soft_cost = get_cost("AEGIS_COST_SOFT_USD", "AEGIS_SOLVE_SOFT_COST_USD", 14.0)
    hard_cost = get_cost("AEGIS_COST_HARD_USD", "AEGIS_SOLVE_HARD_COST_USD", 20.0)
    if soft_cost > 0 and hard_cost > 0 and hard_cost < soft_cost:
      hard_cost = soft_cost

    return cls(
        model_name=model_name,
        model_base_url=model_base_url,
        model_api_key=model_api_key,
        spec=spec,
        api_style=api_style,
        anthropic_base_url=anthropic_base_url,
        anthropic_api_key=anthropic_api_key,
        enable_mcp_bootstrap=flag("AEGIS_ENABLE_MCP_BOOTSTRAP", True),
        enable_eng_tools=flag("AEGIS_ENABLE_ENG_TOOLS", True),
        enable_verifier=flag("AEGIS_ENABLE_VERIFIER", True),
        enable_effort_routing=flag("AEGIS_ENABLE_EFFORT_ROUTING", True),
        max_output_tokens=max(1024, max_out),
        compact_at_tokens=max(16_000, compact_at),
        finish_margin_sec=max(15.0, get_float("AEGIS_FINISH_MARGIN_SEC", 180.0)),
        max_fix_rounds=max(0, get_int("AEGIS_MAX_FIX_ROUNDS", 1)),
        max_solve_turns=max(10, get_int("AEGIS_MAX_SOLVE_TURNS", 160)),
        max_fix_turns=max(5, get_int("AEGIS_MAX_FIX_TURNS", 40)),
        max_register_fix_turns=max(
            3, get_int("AEGIS_MAX_REGISTER_FIX_TURNS", 12)
        ),
        solve_soft_input_tokens=max(
            100_000, get_int("AEGIS_SOLVE_SOFT_INPUT_TOKENS", 20_000_000)
        ),
        solve_hard_input_tokens=max(
            200_000, get_int("AEGIS_SOLVE_HARD_INPUT_TOKENS", 28_000_000)
        ),
        solve_soft_cost_usd=soft_cost,
        solve_hard_cost_usd=hard_cost,
        mcp_direct_max_tools=max(1, get_int("AEGIS_MCP_DIRECT_MAX_TOOLS", 64)),
        mcp_direct_max_bytes=max(
            1000, get_int("AEGIS_MCP_DIRECT_MAX_BYTES", 25_000)
        ),
        reasoning_effort_override=override,
    )


_PHASE_PREFERENCES: dict[str, tuple[str, ...]] = {
    "trivial": ("minimal", "low", "medium", "high"),
    "intake": ("medium", "low", "high"),
    "solve": ("high", "medium", "xhigh", "max"),
    "verify": ("xhigh", "max", "high", "medium"),
    "verdict": ("high", "medium", "xhigh", "max"),
    "summarize": ("low", "medium", "minimal", "high"),
}

_EFFORT_DESCENDING: tuple[str, ...] = (
    "max",
    "xhigh",
    "high",
    "medium",
    "low",
    "minimal",
)


def step_down_effort(spec: ModelSpec, current: str | None) -> str | None:
  """Returns the next lower supported effort level, or `None` if unavailable.

  Returns `None` for models with `no_mid_convo_effort_change=True` (e.g., Vertex
  Claude) or when already at the model's lowest supported effort level.
  """
  if not spec.effort_levels or spec.no_mid_convo_effort_change or not current:
    return None
  cur = current.strip().lower()
  try:
    idx = _EFFORT_DESCENDING.index(cur)
  except ValueError:
    return None
  for lower in _EFFORT_DESCENDING[idx + 1 :]:
    if lower in spec.effort_levels:
      return lower
  return None


def select_effort(
    spec: ModelSpec,
    phase: str,
    cfg: HarnessConfig,
) -> str | None:
  """Selects a valid reasoning effort level for `spec` and `phase`.

  Respects `REASONING_EFFORT` override and `AEGIS_ENABLE_EFFORT_ROUTING`.
  Never emits an effort value outside `spec.effort_levels` (for example,
  never sends `"max"` to Gemini 4/Helium).
  """
  if not spec.effort_levels:
    return None
  if cfg.reasoning_effort_override:
    if cfg.reasoning_effort_override in spec.effort_levels:
      return cfg.reasoning_effort_override
    # Coerce "max" -> "xhigh"/"high" on Gemini, or "xhigh" -> "max"/"high" on Claude
    if cfg.reasoning_effort_override == "max":
      for fb in ("xhigh", "high"):
        if fb in spec.effort_levels:
          return fb
    if cfg.reasoning_effort_override == "xhigh":
      for fb in ("max", "high"):
        if fb in spec.effort_levels:
          return fb
    return spec.default_effort
  if not cfg.enable_effort_routing:
    return spec.default_effort
  prefs = _PHASE_PREFERENCES.get(phase, ())
  for level in prefs:
    if level in spec.effort_levels:
      return level
  return spec.default_effort


@dataclasses.dataclass
class PhaseUsage:
  calls: int = 0
  input_tokens: int = 0
  output_tokens: int = 0
  cache_read_tokens: int = 0


class TokenTelemetry:
  """Accumulates per-phase and total token/cost telemetry."""

  def __init__(self, spec: ModelSpec):
    self.spec = spec
    self.by_phase: dict[str, PhaseUsage] = {}
    self.total = PhaseUsage()

  @property
  def input_tokens(self) -> int:
    return self.total.input_tokens

  def record(
      self,
      phase: str,
      input_tokens: int = 0,
      output_tokens: int = 0,
      cache_read_tokens: int = 0,
  ) -> None:
    inp = max(0, int(input_tokens or 0))
    out = max(0, int(output_tokens or 0))
    cached = max(0, min(inp, int(cache_read_tokens or 0)))
    bucket = self.by_phase.setdefault(phase, PhaseUsage())
    bucket.calls += 1
    bucket.input_tokens += inp
    bucket.output_tokens += out
    bucket.cache_read_tokens += cached
    self.total.calls += 1
    self.total.input_tokens += inp
    self.total.output_tokens += out
    self.total.cache_read_tokens += cached

  def _bucket_cost_usd(self, bucket: PhaseUsage) -> float:
    uncached = max(0, bucket.input_tokens - bucket.cache_read_tokens)
    return (
        uncached * self.spec.input_price_per_m / 1_000_000.0
        + bucket.cache_read_tokens
        * self.spec.cached_input_price_per_m
        / 1_000_000.0
        + bucket.output_tokens * self.spec.output_price_per_m / 1_000_000.0
    )

  def estimated_cost_usd(self, phase: str | None = None) -> float:
    if phase is not None:
      bucket = self.by_phase.get(phase)
      return self._bucket_cost_usd(bucket) if bucket is not None else 0.0
    return self._bucket_cost_usd(self.total)

  def phase_breakdown(self) -> dict[str, dict[str, Any]]:
    """Returns per-phase calls, tokens, cache hit rate, and estimated USD."""
    out: dict[str, dict[str, Any]] = {}
    for pname, b in self.by_phase.items():
      hit = (
          100.0 * b.cache_read_tokens / b.input_tokens
          if b.input_tokens > 0
          else 0.0
      )
      out[pname] = {
          "calls": b.calls,
          "input_tokens": b.input_tokens,
          "output_tokens": b.output_tokens,
          "cache_read_tokens": b.cache_read_tokens,
          "cache_hit_pct": round(hit, 1),
          "est_cost_usd": round(self._bucket_cost_usd(b), 4),
      }
    return out

  def summary(self) -> str:
    hit_pct = (
        100.0 * self.total.cache_read_tokens / self.total.input_tokens
        if self.total.input_tokens > 0
        else 0.0
    )
    base = (
        f"telemetry[{self.spec.canonical_id}]: calls={self.total.calls}, "
        f"in={self.total.input_tokens:,} (cache={hit_pct:.1f}%), "
        f"out={self.total.output_tokens:,}, "
        f"est_cost=${self.estimated_cost_usd():.4f}"
    )
    if self.by_phase:
      parts = [
          f"{pname}:{b.calls}c/{b.output_tokens:,}o/${self._bucket_cost_usd(b):.2f}"
          for pname, b in self.by_phase.items()
      ]
      return f"{base}, by_phase={{{', '.join(parts)}}}"
    return base
