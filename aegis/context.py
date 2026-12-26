"""Two-stage proactive context compaction + pinned engineering constraint ledger."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

from aegis.llm_client import (
    CONTEXT_MARGIN,
    CutOff,
    LLMClient,
    LLMError,
    OutOfTime,
    drop_thinking,
    visible_text,
)

STAGE1_TRIM_THRESHOLD = 800
STAGE1_KEEP_CHARS = 400
KEEP_RECENT_RESULTS = 10
KEEP_RECENT_VISUALS = 2
UNREAD_KEEP_CHARS = 600
IMAGE_TOKEN_ESTIMATE = 1200
MAX_TOTAL_IMAGE_B64_BYTES = 12 * 1024 * 1024  # 12 MiB total base64 image cap
STAGE1_TARGET_RATIO = 0.65

SUMMARY_PROMPT = (
    "You are compacting earlier engineering work so the conversation stays "
    "within the context window. Write a concise, high-density structured "
    "engineering state handoff preserving ALL critical facts:\n"
    "1. **Deliverables & Paths**: exact file paths created/modified so far, "
    "their validation status, and remaining deliverables.\n"
    "2. **Verified Numbers & Units**: key computed values, equations, design "
    "loads, code limits, and source references (sheet/page/table).\n"
    "3. **Hard Constraints (`G`-Gates) & Conservative Rules**: every hard "
    "pass/fail gate, safety margin, schema requirement, and conservative "
    "interpretation.\n"
    "4. **Live World-App / MCP State**: queried records, IDs, URLs, work "
    "packages, emails, and completed/pending writebacks.\n"
    "5. **Open Gaps & Next Actions**: unresolved issues, failing checks, and "
    "the exact next step to execute.\n"
    "Be precise; do not drop file paths, IDs, or verified numerical values."
)


@dataclasses.dataclass
class ConstraintLedger:
  """Pinned engineering state preserved verbatim across compaction passes."""

  raw_plan: str = ""
  deliverables: list[str] = dataclasses.field(default_factory=list)
  hard_gates: list[str] = dataclasses.field(default_factory=list)
  verified_numbers: list[str] = dataclasses.field(default_factory=list)
  world_summary: str = ""

  def render(self) -> str:
    parts: list[str] = []
    if self.raw_plan:
      parts.append(f"### Pinned Engineering Plan & Constraint Ledger\n{self.raw_plan[:4000]}")
    if self.deliverables:
      parts.append(
          "### Required Deliverables\n"
          + "\n".join(f"- {d}" for d in self.deliverables)
      )
    if self.hard_gates:
      parts.append(
          "### Hard Safety / Schema Gates (G=1 Required)\n"
          + "\n".join(f"- {g}" for g in self.hard_gates)
      )
    if self.verified_numbers:
      parts.append(
          "### Verified Engineering Values\n"
          + "\n".join(f"- {v}" for v in self.verified_numbers)
      )
    if self.world_summary:
      parts.append(f"### Live World-App Context\n{self.world_summary[:2500]}")
    return "\n\n".join(parts)


def strip_thinking_after(
    messages: list[dict[str, Any]], first_mutated_idx: int
) -> int:
  """Strips `thinking_blocks` from all `assistant` messages at index > `first_mutated_idx`.

  Claude cryptographically binds every `thinking` block signature to the exact
  preceding conversation prefix. Mutating any message at `first_mutated_idx`
  invalidates the signatures of all later assistant turns, while assistant
  turns at index <= `first_mutated_idx` retain valid signatures.
  """
  stripped = 0
  for idx in range(first_mutated_idx + 1, len(messages)):
    m = messages[idx]
    if m.get("role") != "assistant":
      continue
    had_top = bool(m.get("thinking_blocks"))
    psf = m.get("provider_specific_fields")
    had_psf = isinstance(psf, dict) and bool(psf.get("thinking_blocks"))
    if had_top or had_psf:
      drop_thinking(m)
      stripped += 1
  return stripped


def _clip(text: str, limit: int) -> str:
  if len(text) <= limit:
    return text
  head = limit * 2 // 3
  return (
      f"{text[:head]}\n[... {len(text) - limit} chars cut ...]\n"
      f"{text[-(limit - head) :]}"
  )


class ContextManager:
  """Manages proactive 2-stage compaction and emergency context-overflow fallback."""

  def __init__(
      self,
      *,
      compact_at_tokens: int = 160_000,
      keep_recent_results: int = KEEP_RECENT_RESULTS,
      keep_recent_visuals: int = KEEP_RECENT_VISUALS,
      ledger: ConstraintLedger | None = None,
  ):
    self.compact_at_tokens = compact_at_tokens
    self.keep_recent_results = keep_recent_results
    self.keep_recent_visuals = keep_recent_visuals
    self.ledger = ledger or ConstraintLedger()

  @staticmethod
  def estimate_message_tokens(msg: dict[str, Any]) -> int:
    """Estimates tokens for one message (treats base64 images as fixed cost)."""
    tokens = 0
    content = msg.get("content")
    if isinstance(content, str):
      tokens += len(content) // 4
    elif isinstance(content, list):
      for item in content:
        if not isinstance(item, dict):
          tokens += len(str(item)) // 4
        elif item.get("type") == "image_url" or item.get("type") == "image":
          tokens += IMAGE_TOKEN_ESTIMATE
        else:
          tokens += len(json.dumps(item, ensure_ascii=False)) // 4
    if msg.get("tool_calls"):
      tokens += len(json.dumps(msg["tool_calls"], ensure_ascii=False)) // 4
    if msg.get("reasoning_content"):
      tokens += len(str(msg["reasoning_content"])) // 4
    if msg.get("_aegis_images"):
      tokens += IMAGE_TOKEN_ESTIMATE * len(msg["_aegis_images"])
    # Intentionally skip `output_items` (OpenAI Responses encrypted reasoning)
    return max(4, tokens)

  def estimate_tokens(self, messages: list[dict[str, Any]]) -> int:
    return sum(self.estimate_message_tokens(m) for m in messages)

  def compact_threshold(
      self, context_window: int | None, output_ceiling: int
  ) -> int:
    if not context_window:
      return self.compact_at_tokens
    room = min(output_ceiling, context_window // 2)
    return max(
        8_192,
        min(self.compact_at_tokens, context_window - room - CONTEXT_MARGIN),
    )

  @staticmethod
  def _message_image_b64_bytes(msg: dict[str, Any]) -> int:
    total = 0
    content = msg.get("content")
    if isinstance(content, list):
      for p in content:
        if isinstance(p, dict) and p.get("type") == "image_url":
          url = (p.get("image_url") or {}).get("url") or ""
          if isinstance(url, str) and ";base64," in url:
            total += len(url.split(";base64,", 1)[1])
    for img in msg.get("_aegis_images") or ():
      if isinstance(img, dict):
        total += len(str(img.get("data_b64") or ""))
    return total

  def total_image_b64_bytes(self, messages: list[dict[str, Any]]) -> int:
    """Returns total base64 image payload size in bytes across `messages`."""
    return sum(self._message_image_b64_bytes(m) for m in messages)

  def enforce_image_byte_budget(
      self,
      messages: list[dict[str, Any]],
      max_b64_bytes: int = MAX_TOTAL_IMAGE_B64_BYTES,
  ) -> int:
    """Prunes oldest base64 images when total image payload exceeds `max_b64_bytes`."""
    total = self.total_image_b64_bytes(messages)
    if total <= max_b64_bytes:
      return 0
    unread = self.unread_indices(messages)
    # Prune oldest read images first, then unread if still over hard cap
    order = [i for i in range(len(messages)) if i not in unread] + [
        i for i in range(len(messages)) if i in unread
    ]
    pruned = 0
    first_mutated: int | None = None
    for idx in order:
      if total <= max_b64_bytes:
        break
      b = self._message_image_b64_bytes(messages[idx])
      if b <= 0:
        continue
      msg = messages[idx]
      content = msg.get("content")
      if isinstance(content, list) and any(
          isinstance(p, dict) and p.get("type") == "image_url" for p in content
      ):
        labels = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        summary = "; ".join(labels) or "visual inspection"
        msg["content"] = (
            f"[{summary} — image pruned to stay under {max_b64_bytes // (1024 * 1024)}"
            " MiB image budget; re-render if needed]"
        )
        total -= b
        pruned += 1
        first_mutated = (
            idx if first_mutated is None else min(first_mutated, idx)
        )
      elif msg.get("_aegis_images"):
        msg.pop("_aegis_images", None)
        total -= b
        pruned += 1
        first_mutated = (
            idx if first_mutated is None else min(first_mutated, idx)
        )
    if first_mutated is not None:
      strip_thinking_after(messages, first_mutated)
    return pruned

  @staticmethod
  def unread_indices(messages: list[dict[str, Any]]) -> set[int]:
    """Returns indices of tool/visual messages appended after the last assistant turn."""
    last_asst = max(
        (i for i, m in enumerate(messages) if m.get("role") == "assistant"),
        default=0,
    )
    return {
        i
        for i in range(last_asst + 1, len(messages))
        if messages[i].get("role") == "tool" or messages[i].get("_aegis_visual")
    }

  def stage1_trim(
      self,
      messages: list[dict[str, Any]],
      *,
      force: bool = False,
      context_window: int | None = None,
      output_ceiling: int = 32_000,
      reported_tokens: int = 0,
  ) -> tuple[bool, int]:
    """Stage 1: trims stale large tool outputs and prunes old visual images.

    Preserves system prompt, task prompt, unread results, newest
    `keep_recent_results` tool outputs, and newest `keep_recent_visuals`
    visual inspection blocks (unless `force=True`).
    """
    unread = self.unread_indices(messages)
    threshold = self.compact_threshold(context_window, output_ceiling)
    target = int(threshold * STAGE1_TARGET_RATIO)
    est = max(self.estimate_tokens(messages), reported_tokens if force else 0)
    trimmed = 0
    first_mutated: int | None = None

    # 1a. Prune stale visual inspection messages (OpenAI-style _aegis_visual).
    # When force=True, ALWAYS prune all non-unread images regardless of `est`.
    visual_indices = [
        i for i, m in enumerate(messages) if m.get("_aegis_visual")
    ]
    keep_v = 0 if force else self.keep_recent_visuals
    prune_visuals = (
        visual_indices if keep_v == 0 else visual_indices[:-keep_v]
    )
    for idx in prune_visuals:
      if idx in unread:
        continue
      content = messages[idx].get("content")
      if isinstance(content, list) and any(
          isinstance(p, dict) and p.get("type") == "image_url" for p in content
      ):
        labels = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        summary = "; ".join(labels) or "earlier visual inspection"
        img_count = sum(
            1
            for p in content
            if isinstance(p, dict) and p.get("type") == "image_url"
        )
        messages[idx]["content"] = (
            f"[{summary} — {img_count} image(s) pruned to save context; "
            "re-render if needed]"
        )
        est -= img_count * IMAGE_TOKEN_ESTIMATE
        trimmed += 1
        first_mutated = (
            idx if first_mutated is None else min(first_mutated, idx)
        )

    # 1b. Prune stale _aegis_images attached to Anthropic tool results
    anth_img_indices = [
        i for i, m in enumerate(messages) if m.get("_aegis_images")
    ]
    prune_anth = (
        anth_img_indices if keep_v == 0 else anth_img_indices[:-keep_v]
    )
    for idx in prune_anth:
      if idx in unread:
        continue
      count = len(messages[idx].get("_aegis_images") or [])
      if count:
        messages[idx].pop("_aegis_images", None)
        est -= count * IMAGE_TOKEN_ESTIMATE
        trimmed += 1
        first_mutated = (
            idx if first_mutated is None else min(first_mutated, idx)
        )

    # 1c. Batch-trim stale large read/exec tool outputs down to ~65% of
    # threshold so prompt caching stays stable across subsequent turns.
    tool_indices = [
        i for i, m in enumerate(messages) if m.get("role") == "tool"
    ]
    targets = (
        tool_indices
        if force
        else (
            tool_indices[: -self.keep_recent_results]
            if self.keep_recent_results > 0
            else tool_indices
        )
    )
    for idx in targets:
      if idx in unread:
        continue
      if force and context_window and est <= target:
        break
      content = messages[idx].get("content")
      if isinstance(content, str) and len(content) > STAGE1_TRIM_THRESHOLD:
        saved = (len(content) - STAGE1_KEEP_CHARS) // 4
        messages[idx]["content"] = (
            content[:STAGE1_KEEP_CHARS]
            + "\n[... trimmed to save context; re-run tool if needed ...]"
        )
        est -= saved
        trimmed += 1
        first_mutated = (
            idx if first_mutated is None else min(first_mutated, idx)
        )

    if first_mutated is not None:
      strip_thinking_after(messages, first_mutated)
    return trimmed > 0, trimmed

  async def stage2_summarize(
      self,
      messages: list[dict[str, Any]],
      llm_client: LLMClient,
      session: Any,
      *,
      tools: list[dict[str, Any]] | None = None,
      effort: str | None = None,
      reserve: float = 180.0,
  ) -> tuple[bool, int]:
    """Stage 2: replaces older turns with a structured engineering state summary.

    Preserves `messages[0]` (system) and the original user task verbatim
    (merging the compacted state note into `messages[1]` so there are never
    consecutive `user` turns), keeps the Constraint Ledger pinned, strips
    `thinking_blocks` on kept messages whose preceding prefix changed, and
    guarantees kept turns start cleanly on an `assistant` turn.
    """
    cut = len(messages) - 6
    while cut > 2 and messages[cut].get("role") != "assistant":
      cut -= 1
    if cut < 6:
      return False, 0

    try:
      notes = await llm_client.complete(
          messages=messages[:cut]
          + [{"role": "user", "content": SUMMARY_PROMPT}],
          tools=tools,
          session=session,
          phase="summarize",
          effort=effort,
          tool_choice="none",
          reserve=reserve,
          head=None,
      )
    except (LLMError, CutOff, OutOfTime, asyncio.TimeoutError) as exc:
      if session is not None:
        await session.log(
            f"context: stage-2 summary failed ({str(exc)[:200]})"
        )
      return False, 0

    summary_text = visible_text(notes.text)
    if not summary_text:
      return False, 0
    if notes.finish == "length":
      summary_text += "\n[summary truncated at output limit]"

    ledger_block = self.ledger.render()
    combined = (
        "## Compacted Engineering State Summary\n"
        "(Earlier turns were compacted to preserve context headroom.)\n\n"
        + summary_text
    )
    if ledger_block:
      combined += "\n\n" + ledger_block

    orig_task = messages[1].get("_aegis_original_task")
    if not isinstance(orig_task, str):
      raw_c = messages[1].get("content")
      orig_task = (
          raw_c if isinstance(raw_c, str) else json.dumps(raw_c, ensure_ascii=False)
      )

    merged_user = {
        "role": "user",
        "content": f"{orig_task}\n\n{combined}",
        "_aegis_original_task": orig_task,
        "_aegis_compacted": True,
    }

    kept = [dict(m) for m in messages[cut:]]
    # Prefix before `kept` was rewritten by compaction:
    # - drop Claude thinking_blocks on kept assistant turns (prefix signature mismatch)
    # - drop stale OpenAI Responses `output_items` (preserving `content` + `tool_calls`
    #   so function_call <-> function_call_output pairing remains 100% valid!)
    for m in kept:
      if m.get("role") == "assistant":
        drop_thinking(m)
        m.pop("output_items", None)

    replaced = cut - 2
    messages[:] = [messages[0], merged_user] + kept
    if session is not None:
      await session.log(
          f"context: stage-2 replaced {replaced} older messages with"
          " engineering state summary"
      )
    return True, replaced

  async def compact(
      self,
      messages: list[dict[str, Any]],
      llm_client: LLMClient,
      session: Any,
      *,
      tools: list[dict[str, Any]] | None = None,
      force: bool = False,
      effort: str | None = None,
      reserve: float = 180.0,
  ) -> bool:
    """Runs 2-stage proactive compaction (Stage 1 batch-trim -> Stage 2 summary)."""
    pruned_imgs = self.enforce_image_byte_budget(messages)
    did_s1, count_s1 = self.stage1_trim(
        messages,
        force=force,
        context_window=llm_client.context_window,
        output_ceiling=llm_client.output_ceiling,
        reported_tokens=llm_client.last_prompt_tokens,
    )
    if did_s1 or pruned_imgs:
      if session is not None:
        await session.log(
            f"context: stage-1 trimmed {count_s1} stale items"
            + (f" (+{pruned_imgs} oversized images)" if pruned_imgs else "")
        )
      est = self.estimate_tokens(messages)
      llm_client.last_prompt_tokens = est
      threshold = self.compact_threshold(
          llm_client.context_window, llm_client.output_ceiling
      )
      # Only stop after Stage 1 if we are genuinely below threshold!
      if est <= threshold:
        return True

    did_s2, _ = await self.stage2_summarize(
        messages,
        llm_client,
        session,
        tools=tools,
        effort=effort,
        reserve=reserve,
    )
    if did_s2:
      llm_client.last_prompt_tokens = self.estimate_tokens(messages)
      return True
    return bool(did_s1 or pruned_imgs)

  def emergency_cut_unread(
      self,
      messages: list[dict[str, Any]],
      *,
      context_window: int | None = None,
      output_ceiling: int = 32_000,
  ) -> bool:
    """Last-resort overflow recovery: shrinks unread tool outputs & images."""
    unread_idx = sorted(self.unread_indices(messages))
    if not unread_idx:
      return False

    changed = False
    first_mutated: int | None = None
    # First drop images inside unread visual messages if any
    for idx in unread_idx:
      m = messages[idx]
      if m.get("_aegis_visual") and isinstance(m.get("content"), list):
        if any(
            isinstance(p, dict) and p.get("type") == "image_url"
            for p in m["content"]
        ):
          m["content"] = "[Visual image dropped due to emergency context overflow]"
          changed = True
          first_mutated = (
              idx if first_mutated is None else min(first_mutated, idx)
          )
      if m.get("_aegis_images"):
        m.pop("_aegis_images", None)
        changed = True
        first_mutated = (
            idx if first_mutated is None else min(first_mutated, idx)
        )

    large_tools = [
        (i, messages[i])
        for i in unread_idx
        if messages[i].get("role") == "tool"
        and isinstance(messages[i].get("content"), str)
        and len(messages[i]["content"]) > 2 * UNREAD_KEEP_CHARS
    ]
    if not large_tools:
      if first_mutated is not None:
        strip_thinking_after(messages, first_mutated)
      return changed

    share: int | None = None
    if context_window:
      threshold = self.compact_threshold(context_window, output_ceiling)
      rest = (
          self.estimate_tokens(messages)
          - sum(len(m["content"]) for _, m in large_tools) // 4
      )
      avail_tokens = max(0, threshold - rest)
      share = (avail_tokens * 4) // len(large_tools)

    for idx, m in large_tools:
      size = len(m["content"])
      keep = size // 2 if share is None or share >= size - 100 else share
      m["content"] = _clip(m["content"], max(UNREAD_KEEP_CHARS, keep))
      changed = True
      first_mutated = (
          idx if first_mutated is None else min(first_mutated, idx)
      )
    if first_mutated is not None:
      strip_thinking_after(messages, first_mutated)
    return changed
