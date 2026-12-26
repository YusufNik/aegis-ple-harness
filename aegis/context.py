"""Two-stage proactive context compaction, image hysteresis & calibrated estimation."""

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
MAX_TOTAL_IMAGE_B64_BYTES = 12 * 1024 * 1024  # 12 MiB high-water image cap
IMAGE_PRUNE_LOW_WATER_BYTES = 6 * 1024 * 1024  # 6 MiB low-water hysteresis target
STAGE1_TARGET_RATIO = 0.65

SUMMARY_PROMPT = (
    "You are compacting earlier engineering work so the conversation stays "
    "within the context window. Write a concise, high-density structured "
    "engineering state handoff preserving ALL critical facts:\n"
    "1. **Deliverables & Paths**: exact file paths created/modified so far, "
    "their validation status, and remaining deliverables.\n"
    "2. **Verified Numbers & Units**: key computed values, equations, design "
    "loads, code limits, and source references (sheet/page/table).\n"
    "3. **Hard Constraints (`G`-Gates) & Spec Rules**: every hard pass/fail "
    "gate, project basis-of-design precedence, schema requirement, and "
    "reconciliation check.\n"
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
      parts.append(
          f"### Pinned Engineering Plan & Constraint Ledger\n{self.raw_plan[:4000]}"
      )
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


def _append_summary_user_turn(
    prefix: list[dict[str, Any]], prompt: str
) -> list[dict[str, Any]]:
  """Appends `prompt` without creating consecutive `user` turns."""
  out = list(prefix)
  if out and out[-1].get("role") == "user":
    prev = dict(out[-1])
    content = prev.get("content")
    if isinstance(content, str):
      prev["content"] = f"{content}\n\n{prompt}"
    elif isinstance(content, list):
      prev["content"] = [*content, {"type": "text", "text": prompt}]
    else:
      prev["content"] = prompt
    out[-1] = prev
  else:
    out.append({"role": "user", "content": prompt})
  return out


class ContextManager:
  """Manages proactive 2-stage compaction, image hysteresis & overflow recovery."""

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
    # Per-conversation calibration against server-reported prompt tokens
    self._calib_ratio: float = 1.0
    self._tool_schema_tokens: int = 0
    self._calib_samples: int = 0

  @staticmethod
  def estimate_message_tokens(msg: dict[str, Any]) -> int:
    """Estimates raw tokens for one message (treats base64 images as fixed cost)."""
    tokens = 0
    content = msg.get("content")
    if isinstance(content, str):
      tokens += len(content) // 4
    elif isinstance(content, list):
      for item in content:
        if not isinstance(item, dict):
          tokens += len(str(item)) // 4
        elif item.get("type") in ("image_url", "image", "input_image"):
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

  def raw_estimate_tokens(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]] | None = None,
  ) -> int:
    msg_toks = sum(self.estimate_message_tokens(m) for m in messages)
    if tools is not None:
      tool_toks = len(json.dumps(tools, ensure_ascii=False)) // 4
      self._tool_schema_tokens = tool_toks
    else:
      tool_toks = self._tool_schema_tokens if self._calib_samples > 0 else 0
    return msg_toks + tool_toks

  def calibrate(
      self,
      messages: list[dict[str, Any]],
      actual_prompt_tokens: int,
      tools: list[dict[str, Any]] | None = None,
  ) -> float:
    """Updates smoothed per-conversation calibration ratio from real usage."""
    if actual_prompt_tokens <= 0:
      return self._calib_ratio
    raw = self.raw_estimate_tokens(messages, tools=tools)
    if raw < 200:
      return self._calib_ratio
    ratio = max(0.6, min(2.5, actual_prompt_tokens / float(raw)))
    if self._calib_samples == 0:
      self._calib_ratio = ratio
    else:
      self._calib_ratio = 0.7 * self._calib_ratio + 0.3 * ratio
    self._calib_samples += 1
    return self._calib_ratio

  def estimate_tokens(
      self,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]] | None = None,
  ) -> int:
    raw = self.raw_estimate_tokens(messages, tools=tools)
    return int(round(raw * self._calib_ratio))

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
  def _image_part_b64_bytes(part: dict[str, Any]) -> int:
    if part.get("type") == "image_url":
      url = (part.get("image_url") or {}).get("url") or ""
      if isinstance(url, str) and ";base64," in url:
        return len(url.split(";base64,", 1)[1])
    return 0

  @classmethod
  def _message_image_b64_bytes(cls, msg: dict[str, Any]) -> int:
    total = 0
    content = msg.get("content")
    if isinstance(content, list):
      for p in content:
        if isinstance(p, dict):
          total += cls._image_part_b64_bytes(p)
    for img in msg.get("_aegis_images") or ():
      if isinstance(img, dict):
        total += len(str(img.get("data_b64") or ""))
    return total

  def total_image_b64_bytes(self, messages: list[dict[str, Any]]) -> int:
    """Returns total base64 image payload size in bytes across `messages`."""
    return sum(self._message_image_b64_bytes(m) for m in messages)

  def _prune_unread_message_individually(
      self,
      msg: dict[str, Any],
      *,
      total: int,
      max_b64_bytes: int,
  ) -> tuple[int, int]:
    """Prunes oldest individual images inside an unread message, keeping newest >=1."""
    pruned = 0
    content = msg.get("content")
    if isinstance(content, list):
      img_positions = [
          i
          for i, p in enumerate(content)
          if isinstance(p, dict) and p.get("type") == "image_url"
      ]
      if len(img_positions) == 1 and total > max_b64_bytes:
        # Single unread image individually exceeds hard cap (e.g. 2.5 MiB > 2 MiB recovery cap)
        b = self._image_part_b64_bytes(content[img_positions[0]])
        labels = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        summary = "; ".join(labels) or "visual inspection"
        mb_cap = max(1, max_b64_bytes // (1024 * 1024))
        msg["content"] = (
            f"[{summary} — oversized image pruned to stay under {mb_cap}"
            " MiB image budget; re-render at lower DPI if needed]"
        )
        return total - b, 1
      if len(img_positions) > 1:
        # Keep at least the newest image in this unread message (unless it alone exceeds cap)
        drop_set: set[int] = set()
        for pos in img_positions[:-1]:
          if total <= max_b64_bytes:
            break
          b = self._image_part_b64_bytes(content[pos])
          drop_set.add(pos)
          # Also drop preceding label text if present
          if (
              pos > 0
              and isinstance(content[pos - 1], dict)
              and content[pos - 1].get("type") == "text"
              and str(content[pos - 1].get("text") or "").startswith(
                  "[Visual inspection:"
              )
          ):
            drop_set.add(pos - 1)
          total -= b
          pruned += 1
        if drop_set:
          kept_parts = [
              p for i, p in enumerate(content) if i not in drop_set
          ]
          kept_parts.insert(
              0,
              {
                  "type": "text",
                  "text": (
                      f"[{pruned} older image(s) in this batch pruned to stay"
                      " under image budget; newest image(s) retained]"
                  ),
              },
          )
          msg["content"] = kept_parts
        return total, pruned

    aegis_imgs = msg.get("_aegis_images")
    if isinstance(aegis_imgs, list) and len(aegis_imgs) == 1 and total > max_b64_bytes:
      b = (
          len(str(aegis_imgs[0].get("data_b64") or ""))
          if isinstance(aegis_imgs[0], dict)
          else 0
      )
      msg.pop("_aegis_images", None)
      return total - b, 1
    if isinstance(aegis_imgs, list) and len(aegis_imgs) > 1:
      kept_imgs = list(aegis_imgs)
      while len(kept_imgs) > 1 and total > max_b64_bytes:
        dropped = kept_imgs.pop(0)
        b = (
            len(str(dropped.get("data_b64") or ""))
            if isinstance(dropped, dict)
            else 0
        )
        total -= b
        pruned += 1
      if pruned:
        msg["_aegis_images"] = kept_imgs
    return total, pruned

  def enforce_image_byte_budget(
      self,
      messages: list[dict[str, Any]],
      max_b64_bytes: int = MAX_TOTAL_IMAGE_B64_BYTES,
      low_water_bytes: int | None = None,
  ) -> int:
    """Enforces base64 image cap with hysteresis (12 -> 6 MiB) & unread safety.

    When total exceeds `max_b64_bytes`, batch-prunes oldest READ images down to
    `low_water_bytes` (default `min(max_b64_bytes // 2, 6 MiB)`) in one shot so
    subsequent image turns do NOT thrash prompt caching on every turn. For
    unread messages, prunes individual older images inside the message and
    NEVER wipes the newest unread image to zero.
    """
    total = self.total_image_b64_bytes(messages)
    if total <= max_b64_bytes:
      return 0
    if low_water_bytes is None:
      low_water = min(max_b64_bytes // 2, IMAGE_PRUNE_LOW_WATER_BYTES)
    else:
      low_water = min(max_b64_bytes, max(0, low_water_bytes))

    unread = self.unread_indices(messages)
    read_order = [i for i in range(len(messages)) if i not in unread]
    unread_order = [i for i in range(len(messages)) if i in unread]
    pruned = 0
    first_mutated: int | None = None

    # Pass 1: Batch-prune oldest READ images down to `low_water`
    for idx in read_order:
      if total <= low_water:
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
        mb_cap = max(1, max_b64_bytes // (1024 * 1024))
        msg["content"] = (
            f"[{summary} — image pruned to stay under {mb_cap}"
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

    # Pass 2: Only if STILL over `max_b64_bytes`, prune oldest individual unread
    # images without ever wiping the entire unread tail to zero.
    if total > max_b64_bytes:
      for pos_idx, idx in enumerate(unread_order):
        if total <= max_b64_bytes:
          break
        b = self._message_image_b64_bytes(messages[idx])
        if b <= 0:
          continue
        msg = messages[idx]
        # If there are later unread visual messages, we can prune earlier ones;
        # on the final unread message, prune per-image keeping >=1 newest image.
        has_later_unread_img = any(
            self._message_image_b64_bytes(messages[later]) > 0
            for later in unread_order[pos_idx + 1 :]
        )
        if has_later_unread_img:
          content = msg.get("content")
          if isinstance(content, list) and any(
              isinstance(p, dict) and p.get("type") == "image_url"
              for p in content
          ):
            msg["content"] = (
                "[older unread image pruned to stay under image budget;"
                " newer image retained]"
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
        else:
          new_total, n_dropped = self._prune_unread_message_individually(
              msg, total=total, max_b64_bytes=max_b64_bytes
          )
          if n_dropped:
            total = new_total
            pruned += n_dropped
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

  def _simulate_stage1_savings(
      self,
      messages: list[dict[str, Any]],
      *,
      force: bool = False,
  ) -> int:
    """Estimates tokens Stage 1 can save without mutating `messages`."""
    unread = self.unread_indices(messages)
    saved = 0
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
      if isinstance(content, list):
        saved += (
            sum(
                1
                for p in content
                if isinstance(p, dict) and p.get("type") == "image_url"
            )
            * IMAGE_TOKEN_ESTIMATE
        )
    anth_indices = [i for i, m in enumerate(messages) if m.get("_aegis_images")]
    prune_anth = anth_indices if keep_v == 0 else anth_indices[:-keep_v]
    for idx in prune_anth:
      if idx in unread:
        continue
      saved += len(messages[idx].get("_aegis_images") or []) * IMAGE_TOKEN_ESTIMATE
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
      content = messages[idx].get("content")
      if isinstance(content, str) and len(content) > STAGE1_TRIM_THRESHOLD:
        saved += (len(content) - STAGE1_KEEP_CHARS) // 4
    return int(round(saved * self._calib_ratio))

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

    Stops trimming once estimated tokens drop to `target` (`0.65 * threshold`)
    so older evidence is NOT unnecessarily wiped to 400-char stubs!
    """
    unread = self.unread_indices(messages)
    threshold = self.compact_threshold(context_window, output_ceiling)
    target = int(threshold * STAGE1_TARGET_RATIO)
    est = max(self.estimate_tokens(messages), reported_tokens if force else 0)
    trimmed = 0
    first_mutated: int | None = None

    # 1a. Prune stale visual inspection messages (OpenAI-style _aegis_visual).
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
        est -= int(round(img_count * IMAGE_TOKEN_ESTIMATE * self._calib_ratio))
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
        est -= int(round(count * IMAGE_TOKEN_ESTIMATE * self._calib_ratio))
        trimmed += 1
        first_mutated = (
            idx if first_mutated is None else min(first_mutated, idx)
        )

    # 1c. Batch-trim stale large read/exec tool outputs down to `target`
    # (~65% of threshold) in BOTH proactive (force=False) and forced modes!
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
      if est <= target:
        break
      content = messages[idx].get("content")
      if isinstance(content, str) and len(content) > STAGE1_TRIM_THRESHOLD:
        saved = int(
            round(((len(content) - STAGE1_KEEP_CHARS) // 4) * self._calib_ratio)
        )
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

  def _fit_summary_prefix(
      self,
      prefix: list[dict[str, Any]],
      context_window: int | None,
      output_ceiling: int,
  ) -> list[dict[str, Any]]:
    """Returns a shallow copy of `prefix` guaranteed to fit the summarizer window."""
    if not context_window:
      return list(prefix)
    budget = max(
        8_192,
        int((context_window - min(output_ceiling, context_window // 3)) * 0.85),
    )
    if self.estimate_tokens(prefix) <= budget:
      return list(prefix)

    # Trim oversized tool bodies on a copy (leaving live `messages` untouched!)
    copy_msgs = [dict(m) for m in prefix]
    for m in copy_msgs[2:]:
      if self.estimate_tokens(copy_msgs) <= budget:
        break
      if m.get("_aegis_visual") and isinstance(m.get("content"), list):
        m["content"] = "[visual image omitted for summarization]"
      if m.get("_aegis_images"):
        m.pop("_aegis_images", None)
      c = m.get("content")
      if m.get("role") == "tool" and isinstance(c, str) and len(c) > 2000:
        m["content"] = _clip(c, 1600)

    # If still over budget, drop middle turns while preserving system, task, & tail
    while len(copy_msgs) > 6 and self.estimate_tokens(copy_msgs) > budget:
      drop_at = 2
      # Drop assistant + its tool responses atomically where possible
      if copy_msgs[drop_at].get("role") == "assistant":
        end = drop_at + 1
        while end < len(copy_msgs) - 2 and (
            copy_msgs[end].get("role") == "tool"
            or copy_msgs[end].get("_aegis_visual")
        ):
          end += 1
        del copy_msgs[drop_at:end]
      else:
        del copy_msgs[drop_at]
    return copy_msgs

  def _apply_compacted_summary(
      self,
      messages: list[dict[str, Any]],
      cut: int,
      summary_text: str,
  ) -> int:
    """Replaces `messages[2:cut]` with `summary_text` + pinned ledger cleanly."""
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
          raw_c
          if isinstance(raw_c, str)
          else json.dumps(raw_c, ensure_ascii=False)
      )

    merged_user = {
        "role": "user",
        "content": f"{orig_task}\n\n{combined}",
        "_aegis_original_task": orig_task,
        "_aegis_compacted": True,
    }

    kept = [dict(m) for m in messages[cut:]]
    for m in kept:
      if m.get("role") == "assistant":
        drop_thinking(m)
        m.pop("output_items", None)

    replaced = cut - 2
    messages[:] = [messages[0], merged_user] + kept
    return replaced

  def _deterministic_fallback_compact(
      self, messages: list[dict[str, Any]]
  ) -> tuple[bool, int]:
    """Non-LLM emergency drop-middle fallback preserving task, ledger & tail."""
    cut = len(messages) - 6
    while cut > 2 and messages[cut].get("role") != "assistant":
      cut -= 1
    if cut < 4:
      return False, 0

    tool_log: list[str] = []
    for m in messages[2:cut]:
      if m.get("role") == "assistant":
        for tc in m.get("tool_calls") or ():
          fn = tc.get("function") or {}
          tname = fn.get("name") or ""
          targs = str(fn.get("arguments") or "")[:120]
          if tname:
            tool_log.append(f"- {tname}({targs})")
    digest_lines = tool_log[-30:]
    summary = (
        "Deterministic fallback compaction (summarizer unavailable). "
        f"Earlier {cut - 2} messages dropped.\nRecent earlier tool calls:\n"
        + ("\n".join(digest_lines) if digest_lines else "(none)")
    )
    replaced = self._apply_compacted_summary(messages, cut, summary)
    return True, replaced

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
    """Stage 2: summarizes the untouched older prefix into a state handoff.

    Guarantees:
    - Never emits consecutive `user` turns (merges `SUMMARY_PROMPT` if prefix ends on `user`).
    - Fits `summary_input` within `llm_client.context_window` so summary never overflows.
    - Preserves `messages[0]`, original task, pinned `ConstraintLedger`, and
      clean assistant-start `kept` tail with stripped thinking/output_items.
    """
    cut = len(messages) - 6
    while cut > 2 and messages[cut].get("role") != "assistant":
      cut -= 1
    if cut < 6:
      return False, 0

    ctx_win = getattr(llm_client, "context_window", None)
    out_ceil = getattr(llm_client, "output_ceiling", 32_000)
    prefix = self._fit_summary_prefix(messages[:cut], ctx_win, out_ceil)
    summary_messages = _append_summary_user_turn(prefix, SUMMARY_PROMPT)

    try:
      notes = await llm_client.complete(
          messages=summary_messages,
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

    replaced = self._apply_compacted_summary(messages, cut, summary_text)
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
    """Runs smart 2-stage compaction: summarize untouched prefix if Stage 1 won't suffice."""
    pruned_imgs = self.enforce_image_byte_budget(messages)
    threshold = self.compact_threshold(
        llm_client.context_window, llm_client.output_ceiling
    )
    est = max(
        self.estimate_tokens(messages, tools=tools),
        llm_client.last_prompt_tokens if force else 0,
    )

    if pruned_imgs and not force and est <= threshold:
      llm_client.last_prompt_tokens = self.estimate_tokens(
          messages, tools=tools
      )
      return True

    # Predict whether Stage-1 alone brings us safely under threshold
    est_s1_savings = self._simulate_stage1_savings(messages, force=force)
    s1_sufficient = (est - est_s1_savings) <= threshold and est_s1_savings > 0

    if s1_sufficient:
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
        new_est = self.estimate_tokens(messages, tools=tools)
        llm_client.last_prompt_tokens = new_est
        if new_est <= threshold:
          return True

    # Stage 2 FIRST on untouched prefix so summarizer reads full governing specs
    # and benefits from existing prefix cache!
    did_s2, _ = await self.stage2_summarize(
        messages,
        llm_client,
        session,
        tools=tools,
        effort=effort,
        reserve=reserve,
    )
    if did_s2:
      llm_client.last_prompt_tokens = self.estimate_tokens(
          messages, tools=tools
      )
      return True

    # Fallback path when Stage-2 summary failed or conversation was too short:
    # run Stage-1 trim, then deterministic drop-middle if still over threshold.
    did_s1, count_s1 = self.stage1_trim(
        messages,
        force=force,
        context_window=llm_client.context_window,
        output_ceiling=llm_client.output_ceiling,
        reported_tokens=llm_client.last_prompt_tokens,
    )
    if did_s1 and session is not None:
      await session.log(f"context: fallback stage-1 trimmed {count_s1} items")
    post_s1_est = self.estimate_tokens(messages, tools=tools)
    if post_s1_est <= threshold and (did_s1 or pruned_imgs):
      llm_client.last_prompt_tokens = post_s1_est
      return True

    if force or post_s1_est > threshold:
      did_fb, rep = self._deterministic_fallback_compact(messages)
      if did_fb:
        if session is not None:
          await session.log(
              f"context: deterministic fallback replaced {rep} older messages"
          )
        llm_client.last_prompt_tokens = self.estimate_tokens(
            messages, tools=tools
        )
        return True

    if did_s1 or pruned_imgs:
      llm_client.last_prompt_tokens = post_s1_est
      return True
    return False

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
