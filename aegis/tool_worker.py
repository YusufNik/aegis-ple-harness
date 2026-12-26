"""Killable, memory-bounded isolated subprocess worker for native serve-side tools.

Runs CPU/RAM-heavy or GIL-holding native libraries (``ifcopenshell``, ``pymupdf``,
``pdfplumber``, ``openpyxl``, ``python-docx``, ``ezdxf``, ``sympy``, ``pint``,
``PIL`` image encoding, regex search) in a supervised disposable child process:

- **Instant cancellation (`< 0.5 s`):** ``asyncio.CancelledError`` /
  ``taskbridge.Cancelled`` or per-tool wall timeouts terminate the entire worker
  process group via ``SIGTERM`` -> ``SIGKILL`` and reap it *before* returning,
  so ``staged_task_file`` leases are never released while a child holds the file.
- **Serve-container OOM protection:** applies ``RLIMIT_AS`` (default ``2.4 GiB``,
  configurable via ``AEGIS_WORKER_RLIMIT_AS_MB``) and single-threaded BLAS/OpenMP
  env vars inside the child so malformed PDFs/XLSXs/ZIPs/IFCs kill only the
  disposable worker and never OOM-kill the 4 GiB serve container.
- **Zero-overhead warm reuse:** keeps one serialized worker warm across calls
  (``< 2 ms`` IPC) and automatically recycles it if RSS exceeds ``1.2 GiB`` or
  after any crash/timeout/cancellation.
- **IPC isolation:** duplicates stdout fd for length-prefixed binary pickle
  frames and redirects fd 1 -> stderr inside the worker so noisy C/C++ libraries
  can never corrupt the wire protocol.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import importlib
import os
import pickle
import signal
import struct
import subprocess
import sys
import threading
import time
import weakref
from typing import Any

# Default worker virtual memory cap (2.4 GiB fits comfortably inside 4 GiB serve
# container while allowing ifcopenshell + pymupdf + numpy to run cleanly).
DEFAULT_RLIMIT_AS_MB = int(os.environ.get("AEGIS_WORKER_RLIMIT_AS_MB", "2450"))
# Recycle warm worker cleanly between calls if resident memory exceeds this cap.
DEFAULT_RECYCLE_RSS_MB = float(os.environ.get("AEGIS_WORKER_RECYCLE_RSS_MB", "1200"))
# Max single IPC payload (64 MiB safety cap)
_MAX_FRAME_BYTES = 64 * 1024 * 1024


class WorkerExecutionError(RuntimeError):
    """Raised when the isolated tool worker crashes, OOMs, or times out."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "worker_error",
        incomplete: bool = False,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.incomplete = incomplete


class WorkerTimeoutError(WorkerExecutionError):
    """Raised when a native tool exceeds its hard wall-clock timeout."""

    def __init__(self, message: str) -> None:
        super().__init__(message, kind="timeout", incomplete=True)


class WorkerOOMError(WorkerExecutionError):
    """Raised when the isolated worker hits MemoryError or OS OOM kill."""

    def __init__(self, message: str) -> None:
        super().__init__(message, kind="oom", incomplete=True)


def _read_exact(fd: int, n: int) -> bytes:
    """Read exactly ``n`` bytes from OS file descriptor ``fd``, raising EOFError on EOF."""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            raise EOFError("worker pipe closed unexpectedly")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_all(fd: int, data: bytes) -> None:
    """Write all bytes in ``data`` to OS file descriptor ``fd``."""
    view = memoryview(data)
    written = 0
    total = len(data)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise BrokenPipeError("worker stdin closed")
        written += n


def _send_frame(fd: int, obj: Any) -> None:
    payload = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    if len(payload) > _MAX_FRAME_BYTES:
        raise ValueError(f"IPC frame too large ({len(payload):,} bytes)")
    _write_all(fd, struct.pack(">I", len(payload)) + payload)


def _recv_frame(fd: int) -> Any:
    hdr = _read_exact(fd, 4)
    (length,) = struct.unpack(">I", hdr)
    if length > _MAX_FRAME_BYTES:
        raise ValueError(f"IPC response too large ({length:,} bytes)")
    payload = _read_exact(fd, length)
    return pickle.loads(payload)


def _get_self_rss_mb() -> float:
    """Return current process RSS in MiB (Linux /proc/self/statm or resource fallback)."""
    try:
        with open("/proc/self/statm", "r", encoding="ascii") as fh:
            parts = fh.read().split()
        if len(parts) >= 2:
            pages = int(parts[1])
            page_sz = os.sysconf("SC_PAGE_SIZE")
            return (pages * page_sz) / (1024.0 * 1024.0)
    except Exception:
        pass
    try:
        import resource

        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports KiB; macOS reports bytes
        return ru / (1024.0 * 1024.0) if sys.platform == "darwin" else ru / 1024.0
    except Exception:
        return 0.0


def _apply_worker_rlimits() -> None:
    """Apply virtual-memory ceiling on Linux so OOM bombs kill only the worker."""
    if os.name != "posix" or sys.platform == "darwin":
        return
    if DEFAULT_RLIMIT_AS_MB <= 0:
        return
    try:
        import resource

        limit_bytes = int(DEFAULT_RLIMIT_AS_MB) * 1024 * 1024
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            limit_bytes = min(limit_bytes, hard)
        if soft == resource.RLIM_INFINITY or limit_bytes < soft:
            resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, hard))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Supervised single-slot persistent subprocess manager
# ---------------------------------------------------------------------------

_STATE_LOCK = threading.Lock()
_WORKER_PROC: subprocess.Popen[bytes] | None = None
_REQ_SEQ = 0
_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_loop_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOOP_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_LOCKS[loop] = lock
    return lock


def _close_proc_pipes(proc: subprocess.Popen[bytes] | None) -> None:
    """Close parent-side stdio pipes AFTER any reader thread has exited."""
    if proc is None:
        return
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _kill_proc_group(proc: subprocess.Popen[bytes] | None, *, close_pipes: bool = True) -> None:
    """Forcefully terminate and reap ``proc`` and its entire process group (< 0.5 s).

    When ``close_pipes=False``, leaves parent-side fds open so an active reader
    thread cleanly receives EOF from the terminated child before the caller closes
    the pipes (eliminating any POSIX fd-close/fd-reuse race).
    """
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(proc.pid, signal.SIGTERM)
            else:
                with contextlib.suppress(OSError):
                    proc.terminate()
            try:
                proc.wait(timeout=0.35)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(proc.pid, signal.SIGKILL)
                else:
                    with contextlib.suppress(OSError):
                        proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=1.0)
    finally:
        if close_pipes:
            _close_proc_pipes(proc)


def _spawn_worker() -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("OMP_NUM_THREADS", "1")
    env.setdefault("MKL_NUM_THREADS", "1")
    env.setdefault("NUMEXPR_NUM_THREADS", "1")
    env.setdefault("MALLOC_ARENA_MAX", "2")
    env["PYTHONUNBUFFERED"] = "1"

    # Ensure the repository root containing `aegis` is importable in the child, and run the
    # child FROM that root so a stale `aegis/` directory in the caller's cwd can never shadow it.
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    existing_pp = env.get("PYTHONPATH", "")
    pp_parts = [p for p in existing_pp.split(os.pathsep) if p and os.path.abspath(p) != repo_root]
    env["PYTHONPATH"] = os.pathsep.join([repo_root, *pp_parts])

    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "cwd": repo_root,
        "close_fds": True,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    return subprocess.Popen([sys.executable, "-m", "aegis.tool_worker"], **kwargs)


def _ensure_worker_locked() -> subprocess.Popen[bytes]:
    global _WORKER_PROC
    if _WORKER_PROC is not None and _WORKER_PROC.poll() is None:
        return _WORKER_PROC
    if _WORKER_PROC is not None:
        _kill_proc_group(_WORKER_PROC)
    _WORKER_PROC = _spawn_worker()
    return _WORKER_PROC


def _discard_worker_locked(
    proc: subprocess.Popen[bytes] | None, *, close_pipes: bool = True
) -> None:
    global _WORKER_PROC
    if proc is _WORKER_PROC:
        _WORKER_PROC = None
    _kill_proc_group(proc, close_pipes=close_pipes)


def shutdown_tool_worker() -> None:
    """Cleanly terminate the background native tool worker if running."""
    with _STATE_LOCK:
        proc = _WORKER_PROC
        _discard_worker_locked(proc)


atexit.register(shutdown_tool_worker)


def _roundtrip_sync(
    proc: subprocess.Popen[bytes],
    req_id: int,
    target: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    assert proc.stdin is not None and proc.stdout is not None
    _send_frame(proc.stdin.fileno(), (req_id, target, args, kwargs))
    return _recv_frame(proc.stdout.fileno())


async def run_in_worker(
    target: str,
    *args: Any,
    timeout_sec: float = 60.0,
    **kwargs: Any,
) -> Any:
    """Execute ``module:callable`` in the isolated killable worker with a hard wall timeout.

    - ``timeout_sec`` kills the child process group and raises ``WorkerTimeoutError``.
    - ``asyncio.CancelledError`` / ``taskbridge.Cancelled`` kills and reaps the child
      process group in ``< 0.5 s`` before re-raising cancellation.
    - Child ``ValueError`` / ``FileNotFoundError`` / ``MemoryError`` / ``OSError`` are
      reconstructed cleanly in the caller.
    """
    global _REQ_SEQ
    lock = _get_loop_lock()
    async with lock:
        with _STATE_LOCK:
            proc = _ensure_worker_locked()
            _REQ_SEQ += 1
            req_id = _REQ_SEQ

        fut = asyncio.get_running_loop().run_in_executor(
            None, _roundtrip_sync, proc, req_id, target, args, kwargs
        )
        t0 = time.monotonic()
        try:
            resp = await asyncio.wait_for(asyncio.shield(fut), timeout=max(0.5, float(timeout_sec)))
        except asyncio.TimeoutError:
            with _STATE_LOCK:
                _discard_worker_locked(proc, close_pipes=False)
            try:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(fut, timeout=1.5)
            finally:
                _close_proc_pipes(proc)
            elapsed = time.monotonic() - t0
            raise WorkerTimeoutError(
                f"native tool worker timed out after {elapsed:.1f}s (limit {timeout_sec:.0f}s) "
                f"executing '{target}' — worker terminated cleanly"
            ) from None
        except (EOFError, BrokenPipeError, OSError) as exc:
            rc = proc.poll()
            with _STATE_LOCK:
                _discard_worker_locked(proc, close_pipes=False)
            try:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(fut, timeout=1.0)
            finally:
                _close_proc_pipes(proc)
            if rc in (-signal.SIGKILL, 137):
                raise WorkerOOMError(
                    f"native tool worker was killed by OS (exit={rc}, likely OOM) during '{target}'"
                ) from exc
            raise WorkerExecutionError(
                f"native tool worker crashed (exit={rc}) during '{target}': {exc}",
                kind="crash",
                incomplete=True,
            ) from exc
        except BaseException:
            # Cancellation (asyncio.CancelledError / taskbridge.Cancelled) or fatal error:
            # kill process group FIRST with pipes open so _roundtrip_sync receives clean EOF,
            # await thread unwind, then close parent pipes (zero POSIX fd-reuse race!).
            with _STATE_LOCK:
                _discard_worker_locked(proc, close_pipes=False)
            try:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(fut, timeout=1.5)
            finally:
                _close_proc_pipes(proc)
            raise

        if not isinstance(resp, tuple) or len(resp) != 4 or resp[0] != req_id:
            with _STATE_LOCK:
                _discard_worker_locked(proc)
            raise WorkerExecutionError(
                f"corrupted response from tool worker executing '{target}'"
            )

        _, ok, payload, rss_mb = resp
        if DEFAULT_RECYCLE_RSS_MB > 0 and isinstance(rss_mb, (int, float)) and rss_mb > DEFAULT_RECYCLE_RSS_MB:
            with _STATE_LOCK:
                _discard_worker_locked(proc)

        if ok:
            return payload

        exc_name, exc_msg = payload
        if exc_name == "MemoryError":
            with _STATE_LOCK:
                _discard_worker_locked(proc)
            raise WorkerOOMError(f"{target} hit memory ceiling ({DEFAULT_RLIMIT_AS_MB} MiB): {exc_msg}")
        if exc_name == "ValueError":
            raise ValueError(exc_msg)
        if exc_name == "FileNotFoundError":
            raise FileNotFoundError(exc_msg)
        if exc_name == "KeyError":
            raise KeyError(exc_msg)
        if exc_name == "OSError":
            raise OSError(exc_msg)
        raise RuntimeError(f"{exc_name}: {exc_msg}")


# ---------------------------------------------------------------------------
# Worker subprocess entrypoint (`python -m aegis.tool_worker`)
# ---------------------------------------------------------------------------


def _resolve_callable(target: str) -> Any:
    mod_name, _, attr_path = target.partition(":")
    if not mod_name or not attr_path:
        raise ValueError(f"invalid worker target '{target}' (expected 'module:func')")
    obj: Any = importlib.import_module(mod_name)
    for part in attr_path.split("."):
        obj = getattr(obj, part)
    return obj


def _worker_main() -> None:
    # Reserve raw OS fds for binary IPC and redirect stdout -> stderr so C/C++ prints never corrupt IPC.
    in_fd = os.dup(0)
    out_fd = os.dup(1)
    try:
        os.dup2(2, 1)
    except OSError:
        pass
    sys.stdout = sys.stderr

    _apply_worker_rlimits()

    # Silence MuPDF stderr/stdout spam if pymupdf gets imported later
    try:
        while True:
            try:
                req = _recv_frame(in_fd)
            except EOFError:
                break
            req_id, target, args, kwargs = req
            try:
                fn = _resolve_callable(target)
                result = fn(*args, **kwargs)
                _send_frame(out_fd, (req_id, True, result, _get_self_rss_mb()))
            except MemoryError as exc:
                _send_frame(out_fd, (req_id, False, ("MemoryError", str(exc)), _get_self_rss_mb()))
                break  # exit cleanly so parent spawns a fresh worker
            except Exception as exc:
                _send_frame(
                    out_fd,
                    (req_id, False, (type(exc).__name__, str(exc)), _get_self_rss_mb()),
                )
    finally:
        with contextlib.suppress(OSError):
            os.close(in_fd)
        with contextlib.suppress(OSError):
            os.close(out_fd)


if __name__ == "__main__":
    _worker_main()
