"""Core task-container workspace tools and serve-side file/image helpers.

Provides:
- ``bash``: deadline-capped shell execution (up to 600s) with head/tail clipping
- ``read_file``: line-numbered paged text OR automatic native VLM image block
  (PNG/JPEG/GIF/WEBP) with auto-resize and optional normalized crop
- ``write_file``: chunked <=8 MiB write with append support
- ``edit_file``: exact string replacement with line context
- ``list_files``: fast deterministic workspace inventory
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import posixpath
import shlex
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, AsyncIterator

from PIL import Image

from aegis.tools import ImageBlock, ToolContext, ToolResult

# Chunk size for write_file (guaranteed <= 8 MiB per WebSocket write_file call)
MAX_WRITE_CHUNK_BYTES = 8 * 1024 * 1024
# Chunk size when falling back to exec-based chunked read for >10 MiB files.
# PLE's exec truncates stdout at 100 KB; 64 KiB binary -> ~87.4 KB base64 (< 100 KB).
_CHUNKED_READ_SIZE = 64 * 1024
# Hard cap for serve-side staging of large task files (serve /tmp is 1 GiB)
DEFAULT_MAX_FETCH_BYTES = 100 * 1024 * 1024
# Bounded serve-side LRU file cache inside ctx.scratch_dir/aegis_file_cache
FILE_CACHE_DIRNAME = "aegis_file_cache"
FILE_CACHE_MIN_BYTES = 1 * 1024 * 1024  # cache files >= 1 MiB (validated via stat)
FILE_CACHE_MAX_BYTES = 250 * 1024 * 1024  # <= 250 MiB total cache cap (1 GiB /tmp safe)
# VLM image limits: compact full-sheet budget (1600px, <=900 KiB) prevents multi-MB
# payloads from slowing LLM calls, while cropped zooms retain high-res 2048px PNG detail.
MAX_VLM_IMAGE_BYTES = 900 * 1024
MAX_VLM_CROP_BYTES = 1_500_000
MAX_VLM_IMAGE_DIM = 1600
MAX_VLM_CROP_DIM = 2048

_IMAGE_SIGNATURES: list[tuple[bytes, str]] = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
]


def detect_image_mime(data: bytes) -> str | None:
    """Detect PNG/JPEG/GIF/WEBP magic bytes without relying on file extension."""
    for sig, mime in _IMAGE_SIGNATURES:
        if data.startswith(sig):
            return mime
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def resolve_path(path: str, workdir: str) -> str:
    """Resolve a POSIX path relative to the task container's ``workdir``."""
    raw = str(path or "").strip()
    if not raw:
        return posixpath.normpath(workdir or "/")
    if posixpath.isabs(raw):
        return posixpath.normpath(raw)
    base = workdir or "/"
    return posixpath.normpath(posixpath.join(base, raw))


def sanitize_utf8(text: str) -> str:
    """Replace any lone surrogates or invalid UTF-8 sequences safely."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def clip_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Head/tail clip text to ``max_chars`` preserving 60% head and 40% tail."""
    text = sanitize_utf8(text)
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    if max_chars < 120:
        return text[:max_chars], True
    omitted_budget = 80
    keep = max_chars - omitted_budget
    head_len = int(keep * 0.6)
    tail_len = keep - head_len
    omitted = len(text) - head_len - tail_len
    marker = f"\n\n[... truncated {omitted:,} chars (showing head + tail) ...]\n\n"
    return f"{text[:head_len]}{marker}{text[-tail_len:]}", True


def json_result(
    payload: dict[str, Any],
    *,
    images: list[ImageBlock] | None = None,
    is_error: bool = False,
    metadata: dict[str, Any] | None = None,
) -> ToolResult:
    """Serialize a structured engineering audit dictionary into a ToolResult."""
    text = json.dumps(payload, indent=2, ensure_ascii=False, default=str)
    return ToolResult(
        text=text,
        images=images or [],
        is_error=is_error,
        metadata=metadata or {},
    )


def validate_crop_box(crop: Any) -> tuple[float, float, float, float] | None:
    """Validate optional normalized ``[x0, y0, x1, y1]`` crop box in ``[0, 1]``."""
    if crop is None:
        return None
    if not isinstance(crop, (list, tuple)) or len(crop) != 4:
        raise ValueError("crop must be a 4-element list [x0, y0, x1, y1] in [0, 1]")
    vals = [float(v) for v in crop]
    x0, y0, x1, y1 = vals
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError(
            f"crop coordinates must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1, got {vals}"
        )
    return (x0, y0, x1, y1)


def encode_image_for_vlm(
    img_bytes: bytes,
    *,
    label: str = "",
    max_dim: int | None = None,
    max_bytes: int | None = None,
    crop: tuple[float, float, float, float] | None = None,
    preserve_crop_detail: bool = False,
) -> tuple[ImageBlock, dict[str, Any]]:
    """Decode, optionally crop, downscale if large, and encode an image for VLM input.

    Defaults to compact 1600px / <=900 KiB (converting large opaque PNGs to crisp JPEG q=88)
    for full sheets, while preserving high-res 2048px PNG when ``crop`` or
    ``preserve_crop_detail=True`` is specified. Always stays strictly <= 4 MiB decoded.
    """
    is_crop_mode = (crop is not None) or preserve_crop_detail
    eff_max_dim = max_dim if max_dim is not None else (MAX_VLM_CROP_DIM if is_crop_mode else MAX_VLM_IMAGE_DIM)
    eff_max_bytes = max_bytes if max_bytes is not None else (MAX_VLM_CROP_BYTES if is_crop_mode else MAX_VLM_IMAGE_BYTES)

    orig_mime = detect_image_mime(img_bytes)
    with Image.open(io.BytesIO(img_bytes)) as im_raw:
        orig_w, orig_h = im_raw.size
        im = im_raw.copy()

    if crop is not None:
        x0, y0, x1, y1 = crop
        box = (
            max(0, int(round(x0 * orig_w))),
            max(0, int(round(y0 * orig_h))),
            min(orig_w, int(round(x1 * orig_w))),
            min(orig_h, int(round(y1 * orig_h))),
        )
        if box[2] <= box[0] or box[3] <= box[1]:
            raise ValueError(f"crop box {crop} resulted in empty region on {orig_w}x{orig_h} image")
        im = im.crop(box)

    cur_w, cur_h = im.size
    resized = False
    if max(cur_w, cur_h) > eff_max_dim:
        # Convert 1-bit/paletted/exotic modes BEFORE LANCZOS downscaling so thin CAD lines
        # on 1-bit scans anti-alias properly instead of vanishing.
        if im.mode == "1":
            im = im.convert("L")
        elif im.mode not in ("RGB", "RGBA", "L", "LA"):
            im = im.convert("RGBA" if "transparency" in im.info else "RGB")
        scale = eff_max_dim / float(max(cur_w, cur_h))
        new_size = (max(1, int(round(cur_w * scale))), max(1, int(round(cur_h * scale))))
        im = im.resize(new_size, Image.Resampling.LANCZOS)
        cur_w, cur_h = im.size
        resized = True

    # Fast path: no crop, no resize, already non-GIF supported format and within byte budget
    if (
        crop is None
        and not resized
        and orig_mime in ("image/png", "image/jpeg", "image/webp")
        and len(img_bytes) <= eff_max_bytes
    ):
        out_bytes = img_bytes
        out_mime = orig_mime
    else:
        # Try lossless PNG first (crisp for CAD/engineering drawings & text!)
        buf = io.BytesIO()
        save_im = im if im.mode in ("RGB", "RGBA", "L", "LA") else im.convert("RGB")
        save_im.save(buf, format="PNG", optimize=True)
        out_bytes = buf.getvalue()
        out_mime = "image/png"

        # If PNG exceeds eff_max_bytes, flatten alpha onto white & convert to crisp JPEG q=88
        if len(out_bytes) > eff_max_bytes:
            if im.mode in ("RGBA", "LA"):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.split()[-1])
                rgb_im = bg
            else:
                rgb_im = im.convert("RGB")
            for quality in (88, 80, 72):
                jbuf = io.BytesIO()
                rgb_im.save(jbuf, format="JPEG", quality=quality, optimize=True)
                if len(jbuf.getvalue()) <= eff_max_bytes:
                    out_bytes = jbuf.getvalue()
                    out_mime = "image/jpeg"
                    break
            else:
                # Progressive downscale fallback until strictly under eff_max_bytes
                work_im = rgb_im
                while len(out_bytes) > eff_max_bytes and max(work_im.size) > 512:
                    work_im = work_im.resize(
                        (max(1, int(work_im.width * 0.75)), max(1, int(work_im.height * 0.75))),
                        Image.Resampling.LANCZOS,
                    )
                    cur_w, cur_h = work_im.size
                    resized = True
                    jbuf = io.BytesIO()
                    work_im.save(jbuf, format="JPEG", quality=78, optimize=True)
                    out_bytes = jbuf.getvalue()
                    out_mime = "image/jpeg"

    block = ImageBlock(
        data_b64=base64.b64encode(out_bytes).decode("ascii"),
        mime_type=out_mime,
        label=label,
    )
    info = {
        "orig_width": orig_w,
        "orig_height": orig_h,
        "width": cur_w,
        "height": cur_h,
        "mime_type": out_mime,
        "bytes": len(out_bytes),
        "resized": resized,
        "cropped": crop is not None,
    }
    return block, info


# ---------------------------------------------------------------------------
# Bounded per-session LRU serve-side file cache (ctx.scratch_dir/aegis_file_cache)
# ---------------------------------------------------------------------------

_CACHE_LOCK = threading.Lock()
# Maps norm_cache_dir -> OrderedDict[cache_key, dict(path, size, mtime_ns, session_id, resolved)]
# where cache_key = (session_id, resolved_task_path)
_FILE_CACHE_INDEX: dict[str, OrderedDict[tuple[int, str], dict[str, Any]]] = {}
# Active local cache file paths currently yielded by staged_task_file (protected from eviction)
_ACTIVE_CACHE_PATHS: dict[str, int] = {}


def _cache_dir_for(scratch_dir: str) -> str:
    return os.path.normpath(os.path.join(scratch_dir or "/tmp", FILE_CACHE_DIRNAME))


def _cache_filename(session_id: int, resolved: str, mtime_ns: int, size_bytes: int, suffix: str) -> str:
    digest = hashlib.sha256(
        f"{session_id}:{resolved}:{mtime_ns}:{size_bytes}".encode("utf-8")
    ).hexdigest()[:24]
    clean_suf = suffix if (suffix and len(suffix) <= 12 and "/" not in suffix) else ".bin"
    return f"cache_{digest}{clean_suf}"


async def _stat_task_file(ctx: ToolContext, resolved: str) -> tuple[int, int] | None:
    """Return ``(mtime_ns, size_bytes)`` for ``resolved`` inside task container, or ``None``."""
    qpath = shlex.quote(resolved)
    cmd = (
        "python3 -c 'import os,sys; s=os.stat(sys.argv[1]); print(s.st_mtime_ns, s.st_size)' "
        f"{qpath} 2>/dev/null || stat -c '%Y %s' {qpath}"
    )
    try:
        res = await ctx.session.exec(cmd, timeout_sec=20)
    except Exception:
        return None
    if res.get("exit_code", 1) != 0:
        return None
    lines = [ln.strip() for ln in str(res.get("output") or "").splitlines() if ln.strip()]
    if not lines:
        return None
    parts = lines[-1].split()
    if len(parts) < 2:
        return None
    try:
        mtime_raw = int(parts[0])
        size_bytes = int(parts[1])
    except ValueError:
        return None
    # Normalize Unix seconds (from `stat -c %Y`) to nanoseconds so precision stays consistent
    mtime_ns = mtime_raw * 1_000_000_000 if mtime_raw < 10**12 else mtime_raw
    return (mtime_ns, size_bytes)


def _cache_lookup(
    scratch_dir: str,
    session_id: int,
    resolved: str,
) -> dict[str, Any] | None:
    cdir = _cache_dir_for(scratch_dir)
    with _CACHE_LOCK:
        bucket = _FILE_CACHE_INDEX.get(cdir)
        if not bucket:
            return None
        entry = bucket.get((session_id, resolved))
        return dict(entry) if entry is not None else None


def _cache_touch_and_verify(
    scratch_dir: str,
    session_id: int,
    resolved: str,
    mtime_ns: int,
    size_bytes: int,
) -> str | None:
    """If cached entry matches ``(mtime_ns, size_bytes)`` and exists on disk, touch LRU and return path."""
    cdir = _cache_dir_for(scratch_dir)
    key = (session_id, resolved)
    with _CACHE_LOCK:
        bucket = _FILE_CACHE_INDEX.get(cdir)
        if not bucket or key not in bucket:
            return None
        entry = bucket[key]
        local_path = entry["path"]
        if entry["mtime_ns"] == mtime_ns and entry["size"] == size_bytes:
            try:
                if os.path.isfile(local_path) and os.path.getsize(local_path) == size_bytes:
                    bucket.move_to_end(key)
                    return local_path
            except OSError:
                pass
        # Stale or missing on disk: evict entry cleanly
        bucket.pop(key, None)
        if _ACTIVE_CACHE_PATHS.get(local_path, 0) == 0:
            with contextlib.suppress(OSError):
                os.unlink(local_path)
        return None


def _cache_store_bytes(
    scratch_dir: str,
    session_id: int,
    resolved: str,
    mtime_ns: int,
    data: bytes,
    suffix: str = "",
) -> str | None:
    """Atomically store ``data`` into the bounded LRU cache and evict oldest entries over cap."""
    size_bytes = len(data)
    if size_bytes < FILE_CACHE_MIN_BYTES or size_bytes > FILE_CACHE_MAX_BYTES:
        return None

    cdir = _cache_dir_for(scratch_dir)
    os.makedirs(cdir, exist_ok=True)
    if not suffix:
        _, ext = posixpath.splitext(resolved)
        suffix = ext if ext and len(ext) <= 12 else ".bin"
    target_path = os.path.join(
        cdir, _cache_filename(session_id, resolved, mtime_ns, size_bytes, suffix)
    )

    # Atomic write via temporary file in the same cache directory
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_cache_", suffix=suffix, dir=cdir)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, target_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        return None

    key = (session_id, resolved)
    with _CACHE_LOCK:
        bucket = _FILE_CACHE_INDEX.setdefault(cdir, OrderedDict())
        old = bucket.pop(key, None)
        if old is not None and old["path"] != target_path:
            if _ACTIVE_CACHE_PATHS.get(old["path"], 0) == 0:
                with contextlib.suppress(OSError):
                    os.unlink(old["path"])
        bucket[key] = {
            "path": target_path,
            "size": size_bytes,
            "mtime_ns": mtime_ns,
            "session_id": session_id,
            "resolved": resolved,
            "ts": time.monotonic(),
        }
        bucket.move_to_end(key)

        # Enforce total <= FILE_CACHE_MAX_BYTES cap by evicting oldest inactive entries first
        total_bytes = sum(e["size"] for e in bucket.values())
        if total_bytes > FILE_CACHE_MAX_BYTES:
            for ev_key in list(bucket.keys()):
                if total_bytes <= FILE_CACHE_MAX_BYTES:
                    break
                if ev_key == key:
                    continue
                ev_entry = bucket[ev_key]
                ev_path = ev_entry["path"]
                if _ACTIVE_CACHE_PATHS.get(ev_path, 0) > 0:
                    continue
                bucket.pop(ev_key, None)
                total_bytes -= ev_entry["size"]
                with contextlib.suppress(OSError):
                    os.unlink(ev_path)

    return target_path


def clear_file_cache(scratch_dir: str = "/tmp") -> int:
    """Clear the serve-side file cache inside ``scratch_dir`` and return count of removed files."""
    cdir = _cache_dir_for(scratch_dir)
    removed = 0
    with _CACHE_LOCK:
        bucket = _FILE_CACHE_INDEX.pop(cdir, None)
        if bucket:
            for entry in bucket.values():
                p = entry["path"]
                if _ACTIVE_CACHE_PATHS.get(p, 0) == 0:
                    with contextlib.suppress(OSError):
                        os.unlink(p)
                        removed += 1
        if os.path.isdir(cdir):
            for fn in os.listdir(cdir):
                full = os.path.join(cdir, fn)
                if _ACTIVE_CACHE_PATHS.get(full, 0) > 0:
                    continue
                with contextlib.suppress(OSError):
                    if os.path.isdir(full):
                        shutil.rmtree(full, ignore_errors=True)
                    else:
                        os.unlink(full)
                        removed += 1
            with contextlib.suppress(OSError):
                os.rmdir(cdir)
    return removed


async def _fetch_and_maybe_cache(
    ctx: ToolContext,
    path: str,
    *,
    suffix: str = "",
    max_bytes: int = DEFAULT_MAX_FETCH_BYTES,
) -> tuple[bytes | None, str | None, str, int]:
    """Resolve a task file via bounded LRU cache or WebSocket/chunked transfer.

    Returns ``(raw_bytes_or_none, cached_local_path_or_none, resolved_posix_path, size_bytes)``.
    When ``cached_local_path_or_none`` is non-None, the file resides in the serve-side
    LRU cache and ``raw_bytes_or_none`` may be ``None`` (caller reads from disk if needed).
    """
    resolved = resolve_path(path, ctx.workdir)
    session_id = id(ctx.session)

    # 1. Fast path: if this path was previously cached in this session, validate (mtime_ns, size)
    existing = _cache_lookup(ctx.scratch_dir, session_id, resolved)
    stat_info: tuple[int, int] | None = None
    if existing is not None:
        stat_info = await _stat_task_file(ctx, resolved)
        if stat_info is not None:
            mtime_ns, size_bytes = stat_info
            if size_bytes > max_bytes:
                raise ValueError(
                    f"{resolved} is {size_bytes:,} bytes, exceeding tool limit {max_bytes:,} bytes"
                )
            hit_path = _cache_touch_and_verify(
                ctx.scratch_dir, session_id, resolved, mtime_ns, size_bytes
            )
            if hit_path is not None:
                return None, hit_path, resolved, size_bytes

    # 2. Try single-frame WebSocket read_file (<= 10 MiB)
    try:
        data = await ctx.session.read_file(resolved)
        if len(data) > max_bytes:
            raise ValueError(
                f"{resolved} is {len(data):,} bytes, exceeding tool limit {max_bytes:,} bytes"
            )
        cached_path: str | None = None
        if len(data) >= FILE_CACHE_MIN_BYTES:
            if stat_info is None:
                stat_info = await _stat_task_file(ctx, resolved)
            if stat_info is not None and stat_info[1] == len(data):
                cached_path = await asyncio.to_thread(
                    _cache_store_bytes,
                    ctx.scratch_dir,
                    session_id,
                    resolved,
                    stat_info[0],
                    data,
                    suffix,
                )
        return data, cached_path, resolved, len(data)
    except Exception as exc:
        # Only fall back to chunked exec read when read_file rejected due to the 10 MB frame limit
        msg = str(exc).lower()
        if "10 mb" not in msg and "truncated" not in msg and "over the" not in msg:
            raise

    # 3. Chunked fallback via exec for large (>10 MiB) engineering files (PDF/DXF/IFC/ZIP)
    qpath = shlex.quote(resolved)
    if stat_info is None:
        stat_info = await _stat_task_file(ctx, resolved)
    if stat_info is None:
        raise OSError(f"cannot stat {resolved}")
    mtime_ns, total_size = stat_info
    if total_size > max_bytes:
        raise ValueError(
            f"{resolved} is {total_size:,} bytes, exceeding serve-side cap {max_bytes:,} bytes"
        )

    # Re-check cache in case another concurrent call or prior session stat matched
    hit_path = _cache_touch_and_verify(ctx.scratch_dir, session_id, resolved, mtime_ns, total_size)
    if hit_path is not None:
        return None, hit_path, resolved, total_size

    chunks: list[bytes] = []
    offset = 0
    while offset < total_size:
        length = min(_CHUNKED_READ_SIZE, total_size - offset)
        cmd = (
            "python3 -c "
            "'import base64,sys; f=open(sys.argv[1],\"rb\"); "
            "f.seek(int(sys.argv[2])); "
            "sys.stdout.write(base64.b64encode(f.read(int(sys.argv[3]))).decode())' "
            f"{qpath} {offset} {length}"
        )
        res = await ctx.session.exec(cmd, timeout_sec=60)
        if res.get("exit_code", 1) != 0:
            raise OSError(f"chunked read failed on {resolved} at offset {offset}: {res.get('output', '')}")
        if res.get("truncated"):
            raise OSError(
                f"chunked read output was truncated by exec on {resolved} at offset {offset}"
            )
        b64_chunk = res.get("output", "").strip()
        decoded = base64.b64decode(b64_chunk)
        if len(decoded) != length:
            raise OSError(
                f"chunked read length mismatch on {resolved} at offset {offset}: "
                f"expected {length} bytes, got {len(decoded)}"
            )
        chunks.append(decoded)
        offset += len(decoded)

    combined = b"".join(chunks)
    if len(combined) != total_size:
        raise OSError(
            f"chunked read incomplete on {resolved}: expected {total_size} bytes, got {len(combined)}"
        )

    cached_path = await asyncio.to_thread(
        _cache_store_bytes,
        ctx.scratch_dir,
        session_id,
        resolved,
        mtime_ns,
        combined,
        suffix,
    )
    return combined, cached_path, resolved, total_size


async def fetch_file_bytes(
    ctx: ToolContext,
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_FETCH_BYTES,
) -> tuple[bytes, str]:
    """Pull a file from the task container over WebSocket, with >10 MB chunked fallback
    and bounded serve-side LRU caching for files >= 1 MiB.

    Returns ``(raw_bytes, resolved_posix_path)``.
    """
    data, cached_path, resolved, _ = await _fetch_and_maybe_cache(
        ctx, path, max_bytes=max_bytes
    )
    if data is not None:
        return data, resolved
    assert cached_path is not None
    raw = await asyncio.to_thread(Path(cached_path).read_bytes)
    return raw, resolved


@contextlib.asynccontextmanager
async def staged_task_file(
    ctx: ToolContext,
    path: str,
    *,
    suffix: str = "",
    max_bytes: int = DEFAULT_MAX_FETCH_BYTES,
) -> AsyncIterator[tuple[str, str, int]]:
    """Stage a task-container file inside ``ctx.scratch_dir`` (reusing bounded LRU cache
    for files >= 1 MiB, and always deleting non-cached staging files in ``finally``)."""
    data, cached_path, resolved, size_bytes = await _fetch_and_maybe_cache(
        ctx, path, suffix=suffix, max_bytes=max_bytes
    )
    if cached_path is not None:
        with _CACHE_LOCK:
            _ACTIVE_CACHE_PATHS[cached_path] = _ACTIVE_CACHE_PATHS.get(cached_path, 0) + 1
        try:
            yield cached_path, resolved, size_bytes
        finally:
            with _CACHE_LOCK:
                rem = _ACTIVE_CACHE_PATHS.get(cached_path, 1) - 1
                if rem <= 0:
                    _ACTIVE_CACHE_PATHS.pop(cached_path, None)
                else:
                    _ACTIVE_CACHE_PATHS[cached_path] = rem
        return

    assert data is not None
    os.makedirs(ctx.scratch_dir, exist_ok=True)
    if not suffix:
        _, ext = posixpath.splitext(resolved)
        suffix = ext if ext and len(ext) <= 12 else ".bin"
    fd, local_path = tempfile.mkstemp(
        prefix="aegis_stage_",
        suffix=suffix,
        dir=ctx.scratch_dir,
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        yield local_path, resolved, len(data)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(local_path)


def _binary_hint(path: str, size: int) -> str:
    ext = posixpath.splitext(path)[1].lower()
    tool_map = {
        ".pdf": "inspect_pdf / render_pdf_page / extract_drawing_text",
        ".xlsx": "audit_xlsx",
        ".xlsm": "audit_xlsx",
        ".docx": "audit_docx",
        ".zip": "audit_zip",
        ".ifc": "audit_ifc",
        ".dxf": "audit_dxf",
    }
    suggestion = tool_map.get(ext, "bash (python3) or an appropriate serve-side audit tool")
    return (
        f"Binary file '{path}' ({size:,} bytes) cannot be displayed as text. "
        f"Use {suggestion} instead."
    )


def _compute_effective_timeout(requested: int, ctx: ToolContext) -> tuple[int, str | None]:
    clamped = max(1, min(600, int(requested)))
    left = ctx.session.time_left()
    if left is None:
        return clamped, None
    available = left - ctx.finish_margin_sec
    if available >= 1.0:
        effective = max(1, min(clamped, int(available)))
        note = (
            f"timeout capped from {clamped}s to {effective}s to preserve "
            f"{int(ctx.finish_margin_sec)}s finish margin ({int(left)}s left)"
            if effective < clamped
            else None
        )
        return effective, note
    # Inside finish margin: allow only a short command capped well before hard deadline
    fallback = max(1, min(clamped, int(max(1.0, left - 10.0))))
    note = (
        f"LOW TIME WARNING: only {max(0, int(left))}s left (inside {int(ctx.finish_margin_sec)}s "
        f"margin); command capped to {fallback}s — prioritize writing deliverables now"
    )
    return fallback, note


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


async def handle_bash(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return ToolResult(text="error: 'command' must be a non-empty string", is_error=True)

    raw_timeout = args.get("timeout_sec", 120)
    try:
        req_timeout = int(raw_timeout)
    except (TypeError, ValueError):
        return ToolResult(text=f"error: invalid timeout_sec {raw_timeout!r}", is_error=True)

    effective_timeout, cap_note = _compute_effective_timeout(req_timeout, ctx)
    res = await ctx.session.exec(command, timeout_sec=effective_timeout)

    exit_code = res.get("exit_code", -1)
    timed_out = bool(res.get("timed_out", False))
    truncated_by_eval = bool(res.get("truncated", False))
    output = str(res.get("output") or "")

    header_parts = [f"exit_code={exit_code}", f"timeout_sec={effective_timeout}"]
    if timed_out:
        header_parts.append("TIMED_OUT=true")
    if truncated_by_eval:
        header_parts.append("evaluator_truncated=true")
    header = "[" + " ".join(header_parts) + "]"
    if cap_note:
        header = f"{header}\n[{cap_note}]"

    budget = max(500, ctx.max_text_chars - len(header) - 4)
    clipped_out, was_clipped = clip_text(output, budget)
    body = f"{header}\n{clipped_out}" if clipped_out else f"{header}\n(no output)"

    return ToolResult(
        text=body,
        is_error=False,  # Non-zero exit codes are normal bash feedback, not tool dispatch errors
        metadata={
            "exit_code": exit_code,
            "timed_out": timed_out,
            "timeout_sec": effective_timeout,
            "clipped": was_clipped or truncated_by_eval,
        },
    )


async def handle_read_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    data, resolved = await fetch_file_bytes(ctx, path)
    mime = detect_image_mime(data)
    if mime is not None:
        crop = validate_crop_box(args.get("crop"))
        label = resolved if crop is None else f"{resolved} crop {list(crop)}"
        img_block, info = await asyncio.to_thread(
            encode_image_for_vlm, data, label=label, crop=crop
        )
        summary = (
            f"Image '{resolved}' ({info['mime_type']}, {info['orig_width']}x{info['orig_height']}"
            + (f" -> {info['width']}x{info['height']}" if info["resized"] or info["cropped"] else "")
            + f", {info['bytes']:,} bytes) attached for visual inspection."
        )
        return ToolResult(
            text=summary,
            images=[img_block],
            metadata={"path": resolved, "kind": "image", **info},
        )

    # Detect binary files (null byte in first 8 KB or invalid UTF-8 with high control-char ratio)
    sample = data[:8192]
    if b"\x00" in sample:
        return ToolResult(
            text=_binary_hint(resolved, len(data)),
            is_error=False,
            metadata={"path": resolved, "kind": "binary", "bytes": len(data)},
        )

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    lines = text.splitlines()
    total_lines = len(lines)

    offset = max(1, int(args.get("offset", 1)))
    limit = max(1, min(2000, int(args.get("limit", 250))))

    if total_lines == 0:
        return ToolResult(
            text=f"{resolved} (empty file, 0 lines, 0 bytes)",
            metadata={"path": resolved, "kind": "text", "total_lines": 0},
        )

    if offset > total_lines:
        return ToolResult(
            text=f"{resolved}: offset {offset} exceeds total line count ({total_lines})",
            is_error=True,
            metadata={"path": resolved, "total_lines": total_lines},
        )

    start_idx = offset - 1
    end_idx = min(total_lines, start_idx + limit)
    numbered = [f"{i + 1:6d}| {lines[i]}" for i in range(start_idx, end_idx)]
    header = f"File: {resolved} (lines {offset}-{end_idx} of {total_lines}, {len(data):,} bytes)"
    footer = (
        f"\n[... {total_lines - end_idx} more lines; pass offset={end_idx + 1} to continue ...]"
        if end_idx < total_lines
        else ""
    )
    out = header + "\n" + "\n".join(numbered) + footer
    return ToolResult(
        text=out,
        metadata={
            "path": resolved,
            "kind": "text",
            "offset": offset,
            "end_line": end_idx,
            "total_lines": total_lines,
            "bytes": len(data),
        },
    )


async def handle_write_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    content = args.get("content")
    append = bool(args.get("append", False))
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)
    if not isinstance(content, str):
        return ToolResult(text="error: 'content' must be a string", is_error=True)

    resolved = resolve_path(path, ctx.workdir)
    raw = content.encode("utf-8")
    total_size = 0
    chunks_sent = 0

    if not raw:
        total_size = await ctx.session.write_file(resolved, b"", append=append)
        chunks_sent = 1
    else:
        for start in range(0, len(raw), MAX_WRITE_CHUNK_BYTES):
            chunk = raw[start : start + MAX_WRITE_CHUNK_BYTES]
            chunk_append = append or (start > 0)
            total_size = await ctx.session.write_file(resolved, chunk, append=chunk_append)
            chunks_sent += 1

    action = "Appended" if append else "Wrote"
    return ToolResult(
        text=f"{action} {len(raw):,} bytes to {resolved} (total size: {total_size:,} bytes, chunks: {chunks_sent}).",
        metadata={
            "path": resolved,
            "bytes_written": len(raw),
            "total_size": total_size,
            "append": append,
            "chunks": chunks_sent,
        },
    )


async def handle_edit_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    replace_all = bool(args.get("replace_all", False))

    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)
    if not isinstance(old_text, str) or not old_text:
        return ToolResult(text="error: 'old_text' must be a non-empty string", is_error=True)
    if not isinstance(new_text, str):
        return ToolResult(text="error: 'new_text' must be a string", is_error=True)

    data, resolved = await fetch_file_bytes(ctx, path)
    if b"\x00" in data[:8192]:
        return ToolResult(
            text=f"error: cannot edit binary file '{resolved}' with edit_file",
            is_error=True,
        )
    text = data.decode("utf-8")
    count = text.count(old_text)
    if count == 0:
        return ToolResult(
            text=(
                f"error: old_text not found in '{resolved}'. "
                "Use read_file to verify exact whitespace and line breaks."
            ),
            is_error=True,
            metadata={"path": resolved, "matches": 0},
        )
    if count > 1 and not replace_all:
        # Find 1-indexed line numbers of every occurrence to help the caller narrow context
        line_nums: list[int] = []
        pos = 0
        while True:
            idx = text.find(old_text, pos)
            if idx == -1:
                break
            line_nums.append(text.count("\n", 0, idx) + 1)
            pos = idx + len(old_text)
        return ToolResult(
            text=(
                f"error: old_text matched {count} times in '{resolved}' "
                f"(lines {line_nums[:20]}). Provide more surrounding context or set replace_all=true."
            ),
            is_error=True,
            metadata={"path": resolved, "matches": count, "lines": line_nums[:20]},
        )

    first_idx = text.find(old_text)
    edit_line = text.count("\n", 0, first_idx) + 1
    if replace_all:
        updated = text.replace(old_text, new_text)
        replacements = count
    else:
        updated = text.replace(old_text, new_text, 1)
        replacements = 1

    raw = updated.encode("utf-8")
    total_size = 0
    for start in range(0, max(len(raw), 1), MAX_WRITE_CHUNK_BYTES):
        chunk = raw[start : start + MAX_WRITE_CHUNK_BYTES]
        total_size = await ctx.session.write_file(resolved, chunk, append=(start > 0))

    # Build concise line-numbered context snippet around the first edit
    new_lines = updated.splitlines()
    ctx_start = max(1, edit_line - 3)
    added_span = max(1, new_text.count("\n") + 1)
    ctx_end = min(len(new_lines), edit_line + added_span + 3)
    snippet = "\n".join(f"{ln:6d}| {new_lines[ln - 1]}" for ln in range(ctx_start, ctx_end + 1))

    return ToolResult(
        text=(
            f"Edited '{resolved}': replaced {replacements} occurrence(s) "
            f"(new size: {total_size:,} bytes).\nContext around line {edit_line}:\n{snippet}"
        ),
        metadata={
            "path": resolved,
            "replacements": replacements,
            "edit_line": edit_line,
            "total_size": total_size,
        },
    )


async def handle_list_files(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path", ".")
    max_depth = max(1, min(10, int(args.get("max_depth", 4))))
    max_entries = max(1, min(1000, int(args.get("max_entries", 300))))
    pattern = args.get("pattern")
    resolved = resolve_path(str(path), ctx.workdir)

    py_script = (
        "import fnmatch, json, os, sys\n"
        "root, max_d, max_n, pat = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]\n"
        "skip = {'.git', '__pycache__', 'node_modules', '.venv', '.pytest_cache'}\n"
        "if not os.path.exists(root):\n"
        "    print(json.dumps({'error': f'path does not exist: {root}'})); sys.exit(0)\n"
        "entries = []; truncated = False\n"
        "root_norm = os.path.normpath(root)\n"
        "base_depth = 0 if root_norm == '/' else root_norm.count(os.sep)\n"
        "for dirpath, dirnames, filenames in os.walk(root_norm):\n"
        "    dirnames[:] = sorted(d for d in dirnames if d not in skip)\n"
        "    depth = (0 if dirpath == '/' else dirpath.count(os.sep)) - base_depth\n"
        "    if depth >= max_d:\n"
        "        dirnames[:]=[]\n"
        "    for fn in sorted(filenames):\n"
        "        full = os.path.join(dirpath, fn)\n"
        "        rel = os.path.relpath(full, root_norm)\n"
        "        if pat and not (fnmatch.fnmatch(fn, pat) or fnmatch.fnmatch(rel, pat)):\n"
        "            continue\n"
        "        try:\n"
        "            st = os.lstat(full)\n"
        "            sz = st.st_size\n"
        "            is_link = os.path.islink(full)\n"
        "        except OSError:\n"
        "            sz, is_link = -1, False\n"
        "        clean_rel = rel.encode('utf-8', 'replace').decode('utf-8')\n"
        "        entries.append({'path': clean_rel, 'size': sz, 'symlink': is_link})\n"
        "        if len(entries) >= max_n:\n"
        "            truncated = True; break\n"
        "    if truncated:\n"
        "        break\n"
        "clean_root = root_norm.encode('utf-8', 'replace').decode('utf-8')\n"
        "print(json.dumps({'root': clean_root, 'count': len(entries), 'truncated': truncated, 'files': entries}))\n"
    )
    cmd = (
        f"python3 -c {shlex.quote(py_script)} "
        f"{shlex.quote(resolved)} {max_depth} {max_entries} {shlex.quote(str(pattern or ''))}"
    )
    res = await ctx.session.exec(cmd, timeout_sec=30)
    if res.get("exit_code", 1) != 0:
        return ToolResult(
            text=f"error: list_files failed: {res.get('output', '').strip()}",
            is_error=True,
        )
    raw_out = (res.get("output") or "").strip()
    try:
        payload = json.loads(raw_out.splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return ToolResult(text=f"error: unexpected list_files output: {raw_out[:500]}", is_error=True)

    if "error" in payload:
        return ToolResult(text=f"error: {payload['error']}", is_error=True)

    files = payload.get("files", [])
    lines = [
        f"Directory: {payload['root']} ({payload['count']} files"
        + (", truncated" if payload.get("truncated") else "")
        + ")"
    ]
    for entry in files:
        suffix = " [SYMLINK]" if entry.get("symlink") else ""
        lines.append(f"  {entry['size']:>10,d} B  {sanitize_utf8(str(entry['path']))}{suffix}")
    return ToolResult(
        text="\n".join(lines),
        metadata={
            "root": payload["root"],
            "count": payload["count"],
            "truncated": bool(payload.get("truncated")),
        },
    )


# ---------------------------------------------------------------------------
# Tool schemas and handler map
# ---------------------------------------------------------------------------

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "Run a bash shell command inside the task container in workdir. "
                "Timeout is clamped to 1..600s and automatically capped to preserve "
                "remaining task finish margin. Output is head/tail clipped."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Shell command to execute via bash -c.",
                    },
                    "timeout_sec": {
                        "type": "integer",
                        "description": "Timeout in seconds (default 120, max 600).",
                        "default": 120,
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read a file from the task container. For text files, returns 1-indexed "
                "line-numbered pages (offset, limit). For PNG/JPEG/GIF/WEBP images, "
                "automatically returns a native visual image block (with optional normalized "
                "crop [x0, y0, x1, y1] in 0..1 and auto-resizing)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path to file (relative to workdir or absolute).",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "1-indexed start line for text files (default 1).",
                        "default": 1,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max lines to read for text files (default 250, max 2000).",
                        "default": 250,
                    },
                    "crop": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": (
                            "Optional normalized [x0, y0, x1, y1] crop box (0.0 to 1.0) "
                            "when reading an image file."
                        ),
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Write or append UTF-8 text content to a file inside the task container "
                "(automatically chunked <= 8 MiB per WebSocket write)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Destination file path (relative to workdir or absolute).",
                    },
                    "content": {
                        "type": "string",
                        "description": "UTF-8 text content to write.",
                    },
                    "append": {
                        "type": "boolean",
                        "description": "If true, append to existing file instead of overwriting.",
                        "default": False,
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Perform an exact string replacement in a UTF-8 text file in the task "
                "container and return line-numbered context around the edit."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Target text file path.",
                    },
                    "old_text": {
                        "type": "string",
                        "description": "Exact existing substring to replace.",
                    },
                    "new_text": {
                        "type": "string",
                        "description": "Replacement substring.",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace all occurrences instead of requiring a unique match.",
                        "default": False,
                    },
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": (
                "Fast deterministic workspace inventory listing files and byte sizes "
                "inside the task container."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Directory path to scan (default '.').",
                        "default": ".",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Maximum directory depth (default 4, max 10).",
                        "default": 4,
                    },
                    "max_entries": {
                        "type": "integer",
                        "description": "Maximum number of files returned (default 300, max 1000).",
                        "default": 300,
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Optional glob pattern filter (e.g. '*.pdf', '*.ifc').",
                    },
                },
                "required": [],
            },
        },
    },
]

TOOL_HANDLERS = {
    "bash": handle_bash,
    "read_file": handle_read_file,
    "write_file": handle_write_file,
    "edit_file": handle_edit_file,
    "list_files": handle_list_files,
}
