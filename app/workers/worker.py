import gc
import zmq
import socket
import json
import os
import sys
import time
import multiprocessing
import threading
import queue as queue_module
from pathlib import Path
import frontmatter
from datetime import datetime
import logging
import argparse
import uuid
import hashlib

from opentelemetry import context as otel_context, propagate

# Import configuration
from app.cancellation import ConversionCancelled, is_cancelled
from app.config import configure_litellm_logging, get_converted_files_dir, get_settings
# Worker processes sharing this container (MARKDOWN_EMBEDDED_WORKERS, else 1).
from app.converters.docling_options import _workers_in_container as _workers_in_pod
from app.zmq_keepalive import apply_keepalive

# Import chunkers to trigger @register_chunker decorators
import app.chunkers  # noqa: F401


def _read_do_ocr() -> bool:
    """Read DOCLING_DO_OCR env var. Defaults to OFF.

    Read once per request in the parent so the OTel span and the value
    handed to the subprocess always agree.
    """
    return os.getenv("DOCLING_DO_OCR", "false").lower() in ("true", "1", "yes")


def _page_count(file_path: str, markdown: str) -> int:
    """Pages of the source: a PDF's own count, else dbank's page markers, else 1.
    (It was len(markdown) // 2000 — a 1-page table-heavy PDF reported 40 pages.)"""
    try:
        import pymupdf
        with pymupdf.open(file_path) as doc:
            if doc.is_pdf:
                return max(1, doc.page_count)
    except Exception:
        pass
    return max(1, markdown.count("<!-- page "))


def _read_do_table_structure() -> bool:
    """Read DOCLING_DO_TABLE_STRUCTURE env var. Defaults to ON.
    
    Table extraction is 4x slower but preserves table structure in markdown.
    """
    return os.getenv("DOCLING_DO_TABLE_STRUCTURE", "true").lower() in ("true", "1", "yes")


def _read_timeout_seconds() -> int:
    """Hard ceiling on one conversion, in seconds. Default 2h; 0 = none.

    Two guards, because CPU activity proves a conversion is busy, not that it is
    progressing: a STALL (no CPU for DOCLING_STALL_SECONDS, see _ProgressWatch) ends a
    stuck one early, and this ceiling ends one that keeps burning CPU without ever
    finishing. Time spent queued behind other documents does not count — the clock
    starts when this worker takes the job.
    """
    return int(os.getenv("DOCLING_TIMEOUT_SECONDS", "7200"))


class _ProgressWatch:
    """Decides, every poll, whether a running conversion should be cut.

    For docling the signal is its own page handoffs (``progress``, counted inside
    the conversion process by _install_page_progress): pages moving between
    pipeline stages is real progress. Other converters have no such hook, so the
    signal there is the process's CPU time (with its children). ``stalled`` means no CPU for
    DOCLING_STALL_SECONDS (default 600 — longer than an LLM request timeout, so a VLM
    conversion waiting on a slow answer is not mistaken for a stuck one).
    ``timeout`` at the DOCLING_TIMEOUT_SECONDS ceiling (default 2h), busy or not.
    """

    def __init__(self, pid, timeout_seconds: int, progress=None):
        self._deadline = time.monotonic() + timeout_seconds if timeout_seconds > 0 else None
        self.stall_seconds = float(os.getenv("DOCLING_STALL_SECONDS", "600"))
        # docling's own page-handoff counter (see _install_page_progress) when the
        # converter has one: pages moving is progress; CPU alone is only "busy".
        self._progress = progress
        self._seen = progress.value if progress is not None else None
        try:
            import psutil

            self._proc = psutil.Process(pid) if pid else None
        except Exception:  # noqa: BLE001 — without psutil, only the ceiling applies
            self._proc = None
        self._cpu = self._cpu_now()
        self._last_progress = time.monotonic()

    def _cpu_now(self):
        if self._proc is None:
            return None
        try:
            procs = [self._proc, *self._proc.children(recursive=True)]
            total = 0.0
            for p in procs:
                try:
                    t = p.cpu_times()
                    total += t.user + t.system
                except Exception:  # noqa: BLE001 — a child that just exited
                    pass
            return total
        except Exception:  # noqa: BLE001 — the process itself is gone
            return None

    def slice(self) -> float:
        """How long the next blocking wait may last."""
        if self._deadline is None:
            return 2.0
        return max(0.0, min(2.0, self._deadline - time.monotonic()))

    def check(self):
        """None while the conversion may continue, else 'timeout' or 'stalled'."""
        now = time.monotonic()
        if self._deadline is not None and now >= self._deadline:
            return "timeout"
        if self._progress is not None:
            seen = self._progress.value
            if seen != self._seen:
                self._seen, self._last_progress = seen, now
            elif self.stall_seconds > 0 and now - self._last_progress >= self.stall_seconds:
                return "stalled"
            return None
        cpu = self._cpu_now()
        if cpu is not None and (self._cpu is None or cpu > self._cpu + 0.05):
            self._cpu, self._last_progress = cpu, now
        elif self.stall_seconds > 0 and now - self._last_progress >= self.stall_seconds:
            return "stalled"
        return None

# One JSON line per record on stdout, like every pod: Splunk alerts on it.
# LOG_LEVEL / LOG_FORMAT / SERVICE_NAME override.
from shared.logging_setup import configure_logging
configure_logging("markdown-worker")
logger = logging.getLogger(__name__)
configure_litellm_logging()

# Load settings
settings = get_settings()
logger.info(f"Worker starting in {settings.ENVIRONMENT} mode")
logger.info(f"Converted files directory: {settings.CONVERTED_FILES_DIR}")
logger.info(f"ZeroMQ task URL: {settings.zeromq_task_url}")
logger.info(f"ZeroMQ result URL: {settings.zeromq_result_url}")

# ---------------------------------------------------------------------------
# OpenTelemetry setup — initialized once at worker startup
# ---------------------------------------------------------------------------

def _noop_tracer():
    from unittest.mock import MagicMock
    t = MagicMock()
    t.start_as_current_span.return_value.__enter__ = lambda s, *a: MagicMock()
    t.start_as_current_span.return_value.__exit__ = lambda s, *a: None
    return t


def _setup_telemetry():
    """Initialize OTel tracer for this worker process."""
    try:
        import sys
        # Allow both Docker (/app/shared) and local (repo root/shared) paths
        for p in ["/app", str(Path(__file__).parent.parent.parent.parent)]:
            if p not in sys.path:
                sys.path.insert(0, p)
        from shared.utils.telemetry import TelemetryConfigError, init_telemetry
    except Exception as e:
        logger.warning(f"[telemetry] Could not load shared telemetry: {e}. Tracing disabled.")
        return _noop_tracer()

    # The import failing is degradable (no shared module on the path); an OTLP
    # endpoint that is configured but unexportable is not — same policy as the
    # services, so a worker cannot silently be the one pod dropping every span.
    try:
        return init_telemetry("markdown-worker")
    except TelemetryConfigError:
        raise
    except Exception as e:
        logger.warning(f"[telemetry] init failed: {e}. Tracing disabled.")
        return _noop_tracer()

tracer = _setup_telemetry()


def _clean_markdown_content(content: str) -> str:
    """Clean markdown content to handle problematic characters.
    
    This function removes ONLY problematic characters that cause technical issues:
    - Null bytes (\x00) that PostgreSQL cannot store
    - Control characters (0x00-0x1F except newlines/tabs/CR, 0x7F-0x9F) that cause parsing issues
    
    PRESERVES all valid Unicode including:
    - Hebrew (עברית), Arabic (العربية), Chinese (中文)
    - All other valid UTF-8 characters
    - Valid whitespace (newlines, tabs, carriage returns)
    
    By cleaning at the source (markdown converter), all RAG templates
    receive clean, compatible content without needing template-specific fixes.
    
    Args:
        content: Raw markdown content from docling
    
    Returns:
        Cleaned markdown content safe for storage and embedding
    """
    if not content:
        return content
    
    import re
    
    # Remove null bytes (PostgreSQL can't store them)
    content = content.replace('\x00', '')
    
    # Remove control characters that cause parsing issues
    # Keep: \n (0x0A), \r (0x0D), \t (0x09)
    # Remove: All other control chars (0x00-0x08, 0x0B-0x0C, 0x0E-0x1F, 0x7F-0x9F)
    content = re.sub(r'[\x00-\x08\x0B-\x0C\x0E-\x1F\x7F-\x9F]', '', content)
    
    return content


def _letter_count(text: str) -> int:
    import unicodedata
    return sum(1 for c in text if unicodedata.category(c).startswith("L"))


# A letter ratio below this marks docling output unusable (a setting until 1.4.8.5,
# never set to anything else).
_VLM_FALLBACK_MIN_LETTER_RATIO = 0.10


def _docling_output_unusable(markdown: str) -> bool:
    """Detect text-layer garbage — e.g. an embedded font with no ToUnicode CMap,
    where extractors emit glyph/symbol codes with almost no real letters. Such
    documents are only recoverable via the VLM (vision) path."""
    if not markdown or not markdown.strip():
        return True
    letters = _letter_count(markdown)
    if letters == 0:
        return True
    return len(markdown) >= 200 and (letters / len(markdown)) < _VLM_FALLBACK_MIN_LETTER_RATIO


def _vlm_fallback_wanted(file_path: str, markdown: str) -> bool:
    """Whether unusable docling output should be re-read by the VLM.

    PDFs only: the VLM reads rendered PDF pages, and a broken text layer is a PDF
    problem. A table-heavy docx (a form of `|` and blanks) reads as unusable by
    letter ratio, and sending it to the VLM failed the whole file. Other formats
    keep docling's output, unless there is none at all.
    """
    if not _docling_output_unusable(markdown):
        return False
    if Path(file_path).suffix.lower() == ".pdf":
        return True
    if not markdown.strip():
        raise Exception("Unreadable document: docling produced no text — needs review.")
    return False


def _docling_lost_characters(file_path: str, markdown: str) -> bool:
    """Whether docling wrote U+FFFD where the PDF's own text layer has the character
    (the digits and punctuation of some Hebrew fonts, see dbank._LOST_CHARS_MAX)."""
    from app.converters.dbank import _LOST_CHARS_MAX

    lost = markdown.count("\ufffd")
    if lost <= _LOST_CHARS_MAX or Path(file_path).suffix.lower() != ".pdf":
        return False
    import pymupdf
    with pymupdf.open(file_path) as doc:
        return lost - sum(page.get_text().count("\ufffd") for page in doc) > _LOST_CHARS_MAX


def _reread_lost_characters(file_path: str, markdown: str, docling, on_progress=None) -> tuple[str, str]:
    """``(markdown, converter_used)``: a PDF whose characters docling lost is converted
    again with dbank, which sends such pages to the VLM and checks their numbers.
    ``docling``: the loaded converter, reused (a second set of models is ~0.9 GB)."""
    if not _docling_lost_characters(file_path, markdown):
        return markdown, "docling"
    from app.converters.dbank import DbankConverter

    logger.warning("docling lost characters in %s (U+FFFD where the PDF has text) — "
                   "converting again with dbank", file_path)
    try:
        return DbankConverter(docling=docling, on_progress=on_progress).convert(Path(file_path)), "docling+dbank"
    except Exception as e:  # noqa: BLE001 — e.g. no VLM in this deployment: the file still loads
        logger.error("dbank could not re-read %s, its lost characters stay: %s", file_path, e)
        return markdown, "docling"


def _convert_in_subprocess(file_path: str, converter_type: str, do_ocr: bool, result_queue,
                           do_table_structure: bool = True, llm_connector: dict | None = None) -> None:
    """Subprocess target: run a single conversion and put the result on `result_queue`.

    Module-level so multiprocessing can pickle it under the `spawn` start method,
    and so tests can swap in their own callable without monkeypatching.
    ``llm_connector``: the caller's connector for the VLM calls (see vlm_lane).
    """
    import traceback

    from app.converters import vlm_lane

    try:
        vlm_lane.check(llm_connector)
    except vlm_lane.LaneError as e:  # before any work, so the caller gets the reason
        result_queue.put(("error", str(e), traceback.format_exc()))
        return
    with vlm_lane.job(llm_connector):
        _convert_job(file_path, converter_type, do_ocr, result_queue, do_table_structure)


def _convert_job(file_path: str, converter_type: str, do_ocr: bool, result_queue,
                 do_table_structure: bool) -> None:
    try:
        converter_used = converter_type or "docling"
        if converter_type == "docling" or not converter_type:
            from app.converters.docling_options import pdf_converter

            converter = pdf_converter(do_ocr=do_ocr, do_table_structure=do_table_structure, office=True)
            from app.converters import docling_run
            markdown, num_pages, doc_name, doc_origin = docling_run.convert(converter, file_path)

            # Auto-fallback: a broken text layer (e.g. embedded font with no
            # ToUnicode CMap -> glyph garbage) yields markdown with almost no real
            # letters. Retry such docs with the VLM (vision) converter, which reads
            # the rendered page instead of the text layer. Fail loudly if even VLM
            # produces nothing, so the doc is flagged rather than silently indexed.
            if _vlm_fallback_wanted(file_path, markdown):
                logger.warning(
                    "docling output unusable for %s (letters=%d, len=%d) — falling back to VLM",
                    file_path, _letter_count(markdown), len(markdown),
                )
                from app.converters.vlm import VLMConverter

                vlm_markdown = VLMConverter().convert(Path(file_path))
                if _docling_output_unusable(vlm_markdown):
                    raise Exception(
                        "Unreadable document: both docling and VLM produced no usable "
                        "text (likely scanned/encrypted/empty) — needs review."
                    )
                markdown = vlm_markdown
                converter_used = "docling+vlm"
                logger.info("VLM fallback recovered %s (letters=%d)", file_path, _letter_count(markdown))
            else:
                markdown, converter_used = _reread_lost_characters(file_path, markdown, converter)
        else:
            import app.converters  # noqa: F401 — registers every converter
            from app.registry import registry

            cls = registry.get_converter(converter_type)
            if not cls:
                raise ValueError(f"Unknown converter type: {converter_type}")

            converter = cls()
            markdown = converter.convert(Path(file_path))
            num_pages = _page_count(file_path, markdown)
            doc_name = str(Path(file_path).name)
            doc_origin = f"converter:{converter_type}"

        result_queue.put(("success", {
            "markdown": markdown,
            "num_pages": num_pages,
            "doc_name": doc_name,
            "doc_origin": doc_origin,
            "converter_used": converter_used,
        }))
    except Exception as e:
        import traceback
        result_queue.put(("error", str(e), traceback.format_exc()))


# ---------------------------------------------------------------------------
# Warm Docling worker
# ---------------------------------------------------------------------------
# Building a Docling DocumentConverter loads the layout + table-structure models
# into memory (~10-12s on CPU). The original design spawned a fresh process per
# conversion, so EVERY job re-paid that cost — a 1-page PDF took ~14s of which
# <1s was real work. This keeps ONE warm subprocess with the converter built
# once; jobs stream to it and return in ~1s. Process isolation (and the hard
# timeout) is preserved: on timeout the worker is killed and the next job
# transparently respawns it. Table-structure extraction stays enabled.

def _warm_enabled() -> bool:
    return os.getenv("DOCLING_WARM_WORKER", "true").lower() in ("true", "1", "yes")


def _write_warmup_pdf() -> str:
    """Write a tiny 1-page PDF to a temp file and return its path.

    Docling loads its layout/table models lazily on the FIRST .convert(), NOT in
    the DocumentConverter constructor. So a pre-warm that only builds the
    converter signals "ready" with no models resident, and the first real job on
    each worker still pays the full cold model load. Running one throwaway
    conversion of this PDF during pre-warm forces the load up front."""
    import tempfile

    import pymupdf as fitz  # PyMuPDF — already a dependency of the dbank pipeline.

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "warmup")
    fd, path = tempfile.mkstemp(suffix="_docling_warmup.pdf")
    os.close(fd)
    doc.save(path)
    doc.close()
    return path


# Skip eager pre-warm when free memory is below this (GB). Each docling model set
# is ~0.9GB resident; on a memory-tight host, eagerly loading one per worker at
# startup can exhaust RAM and trigger an OOM/jetsam kill. When we skip, models
# still load lazily on the first real job — slower first conversion, but no crash.
_PREWARM_MIN_FREE_GB = float(os.getenv("DOCLING_PREWARM_MIN_FREE_GB", "2.5"))


def _available_memory_gb():
    """RAM this worker may still use in GB, or None if it can't be determined.

    In a pod, the container limit minus what the pod already holds, shared by the
    workers in it: psutil alone reports the NODE, so a worker embedded in the 2 GB
    markdown-api pod on a large node always pre-warmed and the pod was OOM-killed
    (OCP UAT, 2026-11-24). The node's figure still applies when it is smaller."""
    node = None
    try:
        import psutil
        node = psutil.virtual_memory().available / 1073741824
    except Exception:
        pass
    limit = _cgroup_memory_limit_mb()
    if not limit:
        return node
    pod = max(0.0, limit - (_cgroup_anon_mb() or 0.0)) / 1024 / _workers_in_pod()
    return pod if node is None else min(node, pod)


def _cgroup_memory_limit_mb():
    """The container's memory limit in MB (cgroup v2, then v1), or None outside one.

    psutil.virtual_memory() reports the NODE's memory inside a pod, so it cannot
    tell how close the pod is to its OOM kill; the cgroup limit can."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw == "max" or not raw.isdigit() or int(raw) >= 1 << 60:
            return None     # unlimited
        return int(raw) / 1048576
    return None


def _warm_memory_budget_mb():
    """RSS the warm children may hold between jobs, or None for no budget.

    WARM_MEMORY_BUDGET_MB sets it (0 = off); by default it is 70% of the
    container's memory limit (shared by the workers in the pod), and off where
    there is no limit (a laptop)."""
    raw = os.getenv("WARM_MEMORY_BUDGET_MB", "").strip()
    if raw:
        return float(raw) or None
    limit = _cgroup_memory_limit_mb()
    # N embedded workers share one pod: each gets its share, not 70% of it all.
    return limit * 0.7 / _workers_in_pod() if limit else None



def _rss_mb(proc) -> float:
    try:
        import psutil
        return psutil.Process(proc.pid).memory_info().rss / 1048576
    except Exception:  # noqa: BLE001 — gone, or no psutil: nothing to count
        return 0.0


def _enforce_warm_budget(current) -> None:
    """Stop warm children that hold more memory than the budget allows.

    Both warm children live as long as the pod — docling (pre-warmed at start) and
    dbank (from its first job) — and each keeps the memory of the largest document
    it has converted. Two of them sat at ~3.7 GB in a 4.5 GB worker, and the next
    85-page PDF OOM-killed the pod: the job in flight was lost and every ingest
    waited for the restart. Between jobs, then: over budget, the idle other child
    goes first, then the one that just ran. Either respawns on its next job (one
    cold start, ~20 s), which is far cheaper than an OOM kill. Never raises."""
    budget = _warm_memory_budget_mb()
    if not budget:
        return
    try:
        workers = [w for w in (_WARM_DOCLING, _WARM_DBANK) if w._proc is not None]
        total = sum(_rss_mb(w._proc) for w in workers)
        if total <= budget:
            return
        for w in [w for w in workers if w is not current] + [current]:
            if w not in workers or total <= budget:
                continue
            rss = _rss_mb(w._proc)
            logger.warning("Warm children hold %.0f MB (budget %.0f MB); stopping the %s "
                           "child (%.0f MB) — it restarts on its next job",
                           total, budget, w.name, rss)
            w._kill()
            total -= rss
    except Exception as e:  # noqa: BLE001 — a failed check must never fail the job
        logger.warning("Warm memory budget check failed: %s", e)


# (memory.stat, the line with the container's anonymous memory): cgroup v2, then v1.
_MEMORY_STAT = (("/sys/fs/cgroup/memory.stat", "anon"),
                ("/sys/fs/cgroup/memory/memory.stat", "total_rss"))


def _cgroup_anon_mb():
    """Anonymous memory of the whole container (cgroup v2, then v1), or None.

    Not memory.current: that counts the page cache too, which the kernel takes back
    before it OOM-kills; anon is what it cannot."""
    for path, key in _MEMORY_STAT:
        try:
            for line in Path(path).read_text().splitlines():
                if line.startswith(key + " "):
                    return int(line.split()[1]) / 1048576
        except (OSError, ValueError):
            continue
    return None


def _memory_guard_mb():
    """Container memory a conversion may push the pod to before it is stopped, or None.

    MEMORY_GUARD_PERCENT of the container limit (default 90; 0 = off). With no limit
    (a laptop) there is no guard."""
    try:
        percent = float(os.getenv("MEMORY_GUARD_PERCENT", "90"))
    except ValueError:
        percent = 90.0
    limit = _cgroup_memory_limit_mb()
    return limit * percent / 100 if (limit and percent > 0) else None


def _over_memory_guard(proc=None):
    """``(anon_mb, guard_mb)`` when the pod is over the guard, else None. Never raises.

    With several workers in the pod, only the job whose process (``proc``) is the
    largest in the container is stopped: a small job beside a big one is left to
    finish, and of two jobs growing together the larger one goes."""
    try:
        guard = _memory_guard_mb()
        if not guard:
            return None
        anon = _cgroup_anon_mb()
        if anon is None or anon <= guard:
            return None
        if _workers_in_pod() > 1 and proc is not None and not _largest_process(proc):
            return None
        return anon, guard
    except Exception:  # noqa: BLE001 — a failed check must never fail the job
        return None


def _largest_process(proc) -> bool:
    """Whether ``proc`` holds the most memory of any process in the container."""
    import psutil

    mine = _rss_mb(proc)
    for other in psutil.process_iter(["memory_info"]):
        info = other.info.get("memory_info")
        if other.pid != proc.pid and info is not None and info.rss / 1048576 > mine:
            return False
    return True


def _memory_cut_error(conversion_id, name: str, over) -> Exception:
    """The job's error when the guard stopped it: the document, not the service, is the
    problem, so it is not marked retryable — sending it again would do the same."""
    anon, guard = over
    logger.error("[%s] %s conversion stopped: the pod reached %.0f MB of memory (guard "
                 "%.0f MB, MEMORY_GUARD_PERCENT of the limit); stopping the child before "
                 "the kernel OOM-kills the pod", conversion_id, name, anon, guard)
    return MemoryError(
        f"Document too large for this converter's memory: the pod reached {anon:.0f} MB "
        f"(limit guard {guard:.0f} MB) and the conversion was stopped before an OOM kill. "
        "Raise the markdown-api memory limit or convert the document in parts.")


def _stop_other_warm(current) -> None:
    """Before a warm job, stop the other warm child if it is loaded (``current`` None:
    both, before a heavy job in a fresh subprocess).

    The budget check above runs only between jobs, but a job is when memory grows:
    on gke-dev (5.3 GB) the two idle children held ~2.4 GB and a 164-page PDF needed
    ~3 GB more in docling, so the pod was OOM-killed mid-job. With one child loaded
    at a time there is room; the stopped one restarts on its next job (~20 s, only
    when the converter changes). Off where the budget is off (no memory limit, or
    WARM_MEMORY_BUDGET_MB=0). Never raises."""
    if not _warm_memory_budget_mb():
        return
    try:
        for other in (_WARM_DOCLING, _WARM_DBANK):
            if other is current or other._proc is None:
                continue
            with other._lock:
                if other._proc is None:
                    continue
                logger.info("Stopping the idle warm %s child (%.0f MB) before a %s job — "
                            "it restarts on its next job", other.name, _rss_mb(other._proc),
                            current.name if current else "subprocess")
                other._kill()
    except Exception as e:  # noqa: BLE001 — a failed stop must never fail the job
        logger.warning("Stopping the other warm child failed: %s", e)


def _release_freed_memory() -> None:
    """Hand freed heap back to the OS (glibc), and torch's cached GPU memory on a Mac.
    A long-lived child otherwise keeps the RSS of its largest document long after the
    document is done; on a Mac that is ~2.2 GB of GPU cache per child."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001 — macOS / musl: nothing to trim
        pass
    try:
        torch = sys.modules.get("torch")   # never loaded just for this
        if torch is not None and torch.backends.mps.is_available():
            torch.mps.empty_cache()
    except Exception:  # noqa: BLE001 — a failed release must never fail the job
        pass


def _prewarm_convert(convert_fn, label: str) -> None:
    """Force docling's lazy model load by converting a throwaway PDF, so the first
    real job is already warm.

    Memory-guarded: if available RAM is below ``_PREWARM_MIN_FREE_GB`` we SKIP the
    eager load and fall back to lazy loading on the first job — this prevents the
    startup OOM/jetsam kill that eager-loading a ~0.9GB model set per worker would
    otherwise cause on a memory-tight host. Never raises."""
    avail = _available_memory_gb()
    if avail is not None and avail < _PREWARM_MIN_FREE_GB:
        logger.warning(
            "%s pre-warm skipped: %.1fGB available < %.1fGB required "
            "(DOCLING_PREWARM_MIN_FREE_GB); models load lazily on first job",
            label, avail, _PREWARM_MIN_FREE_GB,
        )
        return
    try:
        warmup = _write_warmup_pdf()
        try:
            convert_fn(warmup)
        finally:
            try:
                os.unlink(warmup)
            except OSError:
                pass
    except Exception as e:
        logger.warning("%s pre-warm convert failed; models load on first job: %s", label, e)
    _release_freed_memory()


def _install_page_progress(stage_events, pages_done) -> None:
    """Count docling's page handoffs from inside the conversion process.

    docling's convert() has no progress callback, but its PDF pipeline moves every
    page through a chain of threaded stages (preprocess → layout → ocr →
    layout_postprocess → table → assemble), and each handoff goes through
    ThreadedPipelineStage._emit. Counting there is docling telling us, page by page,
    that work is moving: ``stage_events`` is the stall signal (any stage moving any
    page), ``pages_done`` counts pages through the final 'assemble' stage, for the UI.
    Best-effort: if this docling version is laid out differently, nothing is counted
    and the watch falls back to CPU activity.
    """
    try:
        from docling.pipeline import standard_pdf_pipeline as spp

        original = spp.ThreadedPipelineStage._emit
        if getattr(original, "_ragp_counted", False):
            return

        def _emit(self, items):
            items = list(items)
            if items:
                with stage_events.get_lock():
                    stage_events.value += len(items)
                if getattr(self, "name", "") == "assemble":
                    with pages_done.get_lock():
                        pages_done.value += len(items)
            return original(self, items)

        _emit._ragp_counted = True
        spp.ThreadedPipelineStage._emit = _emit
    except Exception as exc:  # noqa: BLE001
        logger.warning("docling page-progress hook not installed (%s); stall watch uses CPU", exc)

    # docx/pptx have no page handoffs; picture description beats instead.
    from app.converters import picture_description

    def _beat():
        with stage_events.get_lock():
            stage_events.value += 1

    picture_description.on_progress = _beat


def _die_with_parent() -> None:
    """Linux: have the kernel kill this warm child when its worker process dies.

    A warm child blocks in ``in_q.get()`` and never notices its parent is gone. When
    a worker is killed (an OOM kill of the worker, a SIGKILL) the embedded-workers
    supervisor starts a new one with new children, and the old ones (~1 GB each)
    stay behind until the pod runs out of memory. No-op off Linux. Never raises."""
    try:
        import ctypes
        import signal

        # The worker's pid as spawn recorded it: os.getppid() here would already be
        # the reaper's when the worker died before this child got this far.
        spawned_by = multiprocessing.parent_process()
        parent = spawned_by.pid if spawned_by is not None else os.getppid()
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
        if os.getppid() != parent:  # the parent died before the call took effect
            os._exit(0)
    except Exception:  # noqa: BLE001 — not Linux, or no libc: nothing to arm
        pass


def _warm_docling_loop(in_q, out_q, do_ocr: bool, do_table_structure: bool,
                       stage_events=None, pages_done=None) -> None:
    """Persistent docling worker target: build the converter ONCE, then serve
    file paths from `in_q`, putting result tuples on `out_q`. `None` = shutdown."""
    import traceback
    _die_with_parent()
    if stage_events is not None and pages_done is not None:
        _install_page_progress(stage_events, pages_done)
    try:
        from app.converters.docling_options import pdf_converter

        converter = pdf_converter(do_ocr=do_ocr, do_table_structure=do_table_structure, office=True)
        # Load the models now, before signalling ready (see _write_warmup_pdf).
        _prewarm_convert(converter.convert, "docling")
        out_q.put(("ready", None))
    except Exception as e:  # model/import failure → report and exit
        out_q.put(("init_error", str(e), traceback.format_exc()))
        return

    from app.converters import vlm_lane

    while True:
        job = in_q.get()
        if job is None:
            return
        file_path, llm_connector = job
        try:
            with vlm_lane.job(llm_connector):
                from app.converters import docling_run
                markdown, num_pages, doc_name, doc_origin = docling_run.convert(converter, file_path)
                converter_used = "docling"
                def page_done(done, total):
                    # The stall watch reads stage_events; without a beat per
                    # page a long fallback (~10 s a page) was cut as stalled
                    # at 600 s after docling's work was already paid for.
                    if stage_events is not None:
                        with stage_events.get_lock():
                            stage_events.value += 1

                # Same broken-text-layer → VLM fallback as the cold path.
                if _vlm_fallback_wanted(file_path, markdown):
                    from app.converters.vlm import VLMConverter

                    vlm_markdown = VLMConverter(on_progress=page_done).convert(Path(file_path))
                    if _docling_output_unusable(vlm_markdown):
                        raise Exception(
                            "Unreadable document: both docling and VLM produced no usable "
                            "text (likely scanned/encrypted/empty) — needs review."
                        )
                    markdown = vlm_markdown
                    converter_used = "docling+vlm"
                else:
                    markdown, converter_used = _reread_lost_characters(
                        file_path, markdown, converter, page_done)
                reply = ("success", {
                    "markdown": markdown, "num_pages": num_pages,
                    "doc_name": doc_name, "doc_origin": doc_origin,
                    "converter_used": converter_used,
                })
        except Exception as e:
            reply = ("error", str(e), traceback.format_exc())
        result = None   # drop the document before trimming, then answer
        _release_freed_memory()
        out_q.put(reply)


def _await_warm_result(out_q, proc, timeout_seconds: int, conversion_id: str = None,
                       progress=None):
    """Wait for a warm worker's result, polling liveness like the cold path does.

    A bare ``out_q.get(timeout=...)`` cannot tell "still working" from "child is
    gone": when a warm child is OOM-killed it never puts anything, so the caller
    blocks for the FULL timeout while holding the worker lock — which wedges the
    whole daemon, since every conversion in the service funnels through it.
    Observed in the wild as a 163-page PDF stalling all conversions for hours.

    This 2-second slice is also the ONLY point in the service that is awake while
    a conversion runs, which makes it the only place a cancellation can be
    noticed. docling offers no hook of its own: `convert()` takes no cancellation
    token and no progress callback, and its internal stage `stop()` documents that
    a stage stuck in a blocking call is simply abandoned.

    Returns ``(item, reason)`` where reason is None (got a result), 'timeout',
    'stalled', 'died', 'cancelled', or 'memory' (the pod passed the memory guard;
    item is then the ``(anon_mb, guard_mb)`` reading)."""
    watch = _ProgressWatch(getattr(proc, "pid", None), timeout_seconds, progress=progress)
    started = time.monotonic()
    next_note = started + 120
    while True:
        try:
            return out_q.get(timeout=watch.slice()), None
        except queue_module.Empty:
            if proc is None or not proc.is_alive():
                return None, "died"
            if conversion_id and is_cancelled(conversion_id):
                return None, "cancelled"
            cut = watch.check()
            if cut:
                return None, cut
            over = _over_memory_guard(proc)
            if over:
                return over, "memory"
            now = time.monotonic()
            if now >= next_note:  # a long conversion says, once a minute, whether it moves
                next_note = now + 60
                logger.info("[%s] still converting after %.0fs: progress %s, last moved %.0fs ago",
                            conversion_id, now - started,
                            progress.value if progress is not None else "cpu",
                            now - watch._last_progress)


def _await_warm_ready(out_q, proc, name: str):
    """Wait for a just-started warm child's first status, polling its liveness.

    The same wedge as `_await_warm_result`, one step earlier: a child that dies
    while starting (an import error, a config error, an OOM kill while loading
    models) never puts its status, and a bare ``out_q.get(timeout=300)`` held the
    worker lock — every conversion in the service — for the full five minutes per
    attempt. Returns the status tuple; raises once the child is gone or the start
    timeout passes."""
    warm_timeout = int(os.getenv("DOCLING_WARM_START_TIMEOUT", "300"))
    deadline = time.monotonic() + warm_timeout
    while True:
        try:
            return out_q.get(timeout=max(0.1, min(2.0, deadline - time.monotonic())))
        except queue_module.Empty:
            if not proc.is_alive():
                try:  # it may have put its status just before exiting
                    return out_q.get_nowait()
                except queue_module.Empty:
                    raise Exception(f"Warm {name} worker exited (exit={proc.exitcode}) "
                                    "before becoming ready")
            if time.monotonic() >= deadline:
                raise Exception(f"Warm {name} worker did not become ready in {warm_timeout}s")


class _WarmWorker:
    """One long-lived warm subprocess for one converter: lazy start, then restart on a
    timeout, a stall, a cancel, a memory cut, a crash or — for docling — changed
    options. Calls are serialized: the child converts one document at a time.

    Subclasses name the module-level loop the child runs (looked up at start, so tests
    can replace it) and what it is started with."""

    name = ""
    _loop = ""

    def __init__(self) -> None:
        self._ctx = multiprocessing.get_context("spawn")
        self._proc = None
        self._in = None
        self._out = None
        self._opts = None  # what the running child was started with
        self._lock = threading.Lock()

    def _args(self, opts: tuple) -> tuple:
        """Extra arguments for the loop, after its two queues."""
        return ()

    def _progress(self):
        """A shared counter _await_warm_result watches for progress, or None."""
        return None

    def _job_started(self) -> None:
        pass

    def _kill(self) -> None:
        proc = self._proc
        self._proc = self._in = self._out = self._opts = None
        if proc is not None and proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
            if proc.is_alive():
                proc.kill()
                proc.join()

    def _start(self, opts: tuple = ()) -> None:
        t0 = time.monotonic()
        self._in = self._ctx.Queue()
        self._out = self._ctx.Queue()
        self._proc = self._ctx.Process(target=globals()[self._loop],
                                       args=(self._in, self._out, *self._args(opts)), daemon=True)
        self._proc.start()
        self._opts = opts
        # Wait for the models to load. Bounded generously — this cold start is paid
        # once (or once per restart), never per job.
        try:
            status = _await_warm_ready(self._out, self._proc, self.name)
        except Exception:
            self._kill()
            raise
        if status[0] != "ready":
            detail = status[1] if len(status) > 1 else status
            self._kill()
            raise Exception(f"Warm {self.name} worker init failed: {detail}")
        # Timed: a cold start is paid by the job that triggered it, so a slow file
        # right after this line was waiting on the start, not converting.
        logger.info("[timing] Warm %s worker ready (%scold start %.1fs)", self.name,
                    f"options {opts}, " if opts else "", time.monotonic() - t0)

    def _ensure(self, opts: tuple = ()) -> None:
        if self._proc is None or not self._proc.is_alive() or self._opts != opts:
            self._kill()
            self._start(opts)

    def _convert(self, file_path: str, conversion_id: str, timeout_seconds: int,
                 llm_connector: dict | None, opts: tuple, job: tuple | None = None) -> dict:
        with self._lock:
            self._ensure(opts)
            self._job_started()
            self._in.put(job or (file_path, llm_connector))
            item, reason = _await_warm_result(self._out, self._proc, timeout_seconds,
                                              conversion_id, progress=self._progress())
            if reason == "cancelled":
                # Killing the child is the only way to stop docling, and it is the
                # whole point: the slot goes back to the pool now instead of at the
                # end of a conversion nobody is waiting for. The loaded models die
                # with it, so the next job pays a cold start.
                logger.info("[%s] Cancelled mid-conversion; killing warm %s worker",
                            conversion_id, self.name)
                self._kill()
                raise ConversionCancelled(f"conversion {conversion_id} was cancelled")
            if reason == "memory":
                self._kill()
                raise _memory_cut_error(conversion_id, self.name, item)
            if reason == "stalled":
                stall = int(float(os.getenv("DOCLING_STALL_SECONDS", "600")))
                logger.warning("[%s] Conversion stalled: no CPU activity for %ss; "
                               "restarting worker", conversion_id, stall)
                self._kill()
                raise TimeoutError(
                    f"Conversion stalled: no progress (no CPU activity) for {stall}s and was terminated")
            if reason == "timeout":
                # Hung conversion: kill the warm worker so it can't wedge the daemon;
                # the next job respawns it.
                logger.warning("[%s] Warm %s conversion timeout (%ss); restarting worker",
                               conversion_id, self.name, timeout_seconds)
                self._kill()
                raise TimeoutError(
                    f"Conversion exceeded {timeout_seconds}s timeout and was terminated")
            if reason == "died":
                exitcode = self._proc.exitcode if self._proc is not None else None
                logger.error("[%s] Warm %s worker died (exit=%s); restarting worker",
                             conversion_id, self.name, exitcode)
                self._kill()
                raise Exception(
                    f"Warm {self.name} worker died (exit={exitcode}) without producing a "
                    "result — exit=-9 means it was OOM-killed; raise the container "
                    "memory limit or use a lighter converter for this document")
            if self._proc is None or not self._proc.is_alive():
                self._kill()  # died producing this result → clean respawn next time
            if item[0] == "error":
                raise Exception(_job_error(conversion_id, file_path, item))
            return item[1]


class _WarmDoclingWorker(_WarmWorker):
    """The warm docling child; restarted when OCR / table-structure options change.
    Its page-handoff counters drive the heartbeat and the progress watch."""

    name = "docling"
    _loop = "_warm_docling_loop"

    def __init__(self) -> None:
        super().__init__()
        # docling page-handoff counters, created per child in _args (None until then).
        self.stage_events = self.pages_done = None

    def _args(self, opts: tuple) -> tuple:
        self.stage_events = self._ctx.Value("q", 0)
        self.pages_done = self._ctx.Value("q", 0)
        return (*opts, self.stage_events, self.pages_done)

    def _progress(self):
        return self.stage_events

    def _job_started(self) -> None:
        if self.pages_done is not None:
            with self.pages_done.get_lock():
                self.pages_done.value = 0      # per job, for the heartbeat

    def ensure_started(self, do_ocr: bool, do_table_structure: bool) -> None:
        """Pre-warm at daemon startup so the first real conversion is already fast."""
        with self._lock:
            self._ensure((do_ocr, do_table_structure))

    def convert(self, file_path: str, conversion_id: str, do_ocr: bool,
                do_table_structure: bool, timeout_seconds: int,
                llm_connector: dict | None = None) -> dict:
        return self._convert(file_path, conversion_id, timeout_seconds, llm_connector,
                             (do_ocr, do_table_structure))


_WARM_DOCLING = _WarmDoclingWorker()


# ---------------------------------------------------------------------------
# Warm dbank worker
# ---------------------------------------------------------------------------
# The dbank pipeline builds its own docling (table_structure OFF) + VLM client.
# Building docling costs ~8s. A fresh subprocess per job would re-pay that every
# document, so — like docling — keep ONE long-lived subprocess holding a single
# DbankConverter instance; its docling + VLM clients build once and stay warm
# across jobs. Process isolation and the hard timeout are preserved (kill +
# respawn on timeout), unlike running dbank inline in the daemon.

def _warm_dbank_loop(in_q, out_q) -> None:
    """Persistent dbank worker target: build ONE DbankConverter, then serve file
    paths from `in_q`, putting result tuples on `out_q`. `None` = shutdown."""
    import traceback
    _die_with_parent()
    try:
        from app.converters.dbank import DbankConverter
        converter = DbankConverter()  # docling + VLM built lazily on first job, then reused
        # Warm dbank's docling engine directly: the normal routing would drop a
        # non-Hebrew warmup page before docling runs, so call _docling_convert.
        _prewarm_convert(converter._docling_convert, "dbank")
        out_q.put(("ready", None))
    except Exception as e:  # import/init failure → report and exit
        out_q.put(("init_error", str(e), traceback.format_exc()))
        return

    layout = None  # the Inspect overlay's converter: TableFormer on, built on first use
    while True:
        job = in_q.get()
        if job is None:
            return
        if len(job) == 2 and job[0] == "slide-check":
            out_q.put(("success", _check_slide_deck(job[1])))
            continue
        if len(job) == 3 and job[0] == "layout":
            _, file_path, page = job
            try:
                if layout is None:
                    layout = DbankConverter(table_structure=True)
                reply = ("success", layout.page_layout(Path(file_path), page))
            except Exception as e:
                reply = ("error", str(e), traceback.format_exc())
            _release_freed_memory()
            out_q.put(reply)
            continue
        if layout is not None:
            # A second set of models (~100 MB and more), of no use to a conversion: it
            # goes before the document needs the memory. The next Inspect page loads it
            # again (~1 s more); paging through Inspect with no conversion between keeps it.
            layout = None
            gc.collect()   # the models sit in reference cycles
            _release_freed_memory()
        file_path, llm_connector = job
        try:
            from app.converters import vlm_lane

            with vlm_lane.job(llm_connector):
                markdown = converter.convert(Path(file_path))
            reply = ("success", {
                "markdown": markdown,
                "num_pages": _page_count(file_path, markdown),
                "doc_name": str(Path(file_path).name),
                "doc_origin": "converter:dbank",
                "converter_used": "dbank",
            })
        except Exception as e:
            reply = ("error", str(e), traceback.format_exc())
        _release_freed_memory()   # before answering, so the parent's budget check sees it
        out_q.put(reply)


class _WarmDbankWorker(_WarmWorker):
    """The warm dbank child (one DbankConverter: its docling and VLM client stay built)."""

    name = "dbank"
    _loop = "_warm_dbank_loop"

    def convert(self, file_path: str, conversion_id: str, timeout_seconds: int,
                llm_connector: dict | None = None) -> dict:
        return self._convert(file_path, conversion_id, timeout_seconds, llm_connector, ())

    def running(self) -> bool:
        return self._proc is not None and self._proc.is_alive()

    def slide_deck(self, file_path: str, conversion_id: str, timeout_seconds: int) -> str | None:
        """Why the PDF is a slide deck (_check_slide_deck), or None."""
        return self._convert(file_path, conversion_id, timeout_seconds, None, (),
                             job=("slide-check", file_path))

    def layout(self, file_path: str, layout_id: str, page: int, timeout_seconds: int) -> dict:
        """One page's route and boxes (DbankConverter.page_layout) — the Inspect overlay."""
        return self._convert(file_path, layout_id, timeout_seconds, None, (),
                             job=("layout", file_path, page))


_WARM_DBANK = _WarmDbankWorker()


def _layout_task(task: dict, result_sender_socket) -> None:
    """A `layout` task: one page of an original, for the Inspect overlay. Runs in the
    warm dbank child, under its timeout and memory budget. The other warm child is left
    loaded: a one-page job, and stopping docling for each page viewed would cold-start
    a docling ingest's next file. With warm workers off it is refused: inline, docling
    would run in this process with no timeout."""
    layout_id, page = task["layout_id"], int(task["page"])
    reply = {"type": "layout", "layout_id": layout_id}
    try:
        if not _warm_enabled():
            raise RuntimeError("the layout overlay needs warm workers (DOCLING_WARM_WORKER is off)")
        from app import storage
        store = storage.file_store()
        if store is None:
            raise RuntimeError("storage keys unavailable in this build")
        with store.materialize(task["file_key"]) as local:
            try:
                layout = _WARM_DBANK.layout(str(local), layout_id, page, _read_timeout_seconds())
            finally:
                _enforce_warm_budget(_WARM_DBANK)
        reply.update(status="completed", layout=layout)
    except Exception as e:  # noqa: BLE001 — reported to the caller, the worker goes on
        logger.warning("[%s] layout of %s page %s failed: %s", layout_id, task.get("file_key"), page, e)
        reply.update(status="failed", error=str(e)[:500])
    result_sender_socket.send_json(reply)


def _dbank_reads_natively(file_path: str) -> bool | None:
    """True for a PDF or an image (by content, not by name), False otherwise,
    None when the file cannot be read (dbank then reports the real error)."""
    try:
        with open(file_path, "rb") as fh:
            if b"%PDF-" in fh.read(1024):
                return True
        from PIL import Image
        try:
            with Image.open(file_path) as im:
                im.verify()
            return True
        except Exception:
            return False
    except OSError:
        return None


def _check_slide_deck(file_path: str) -> str | None:
    """`is_slide_deck` that never raises: a precheck fault must not cost a document."""
    try:
        from app.converters.slides import is_slide_deck
        return is_slide_deck(file_path)
    except Exception as exc:  # noqa: BLE001 — unreadable file etc.; docling reports it properly
        logger.warning("slide-deck precheck failed for %s: %s", file_path, exc)
        return None


def _slide_deck_target(file_path: str, converter_type: str, do_ocr: bool, result_queue,
                       do_table_structure: bool = True) -> None:
    """The check in a subprocess of its own (see _slide_deck_reason)."""
    result_queue.put(("success", _check_slide_deck(file_path)))


def _slide_deck_reason(file_path: str, conversion_id: str, timeout_seconds: int) -> str | None:
    """Why the PDF is a slide deck, or None — asked outside this process: opening one PDF
    here loaded the PDF library (~85 MB) for the life of the worker.

    The warm dbank child answers when it is running; it converts the file next anyway.
    When it is not, a short subprocess does: starting the child loads dbank's models
    (~20 s in a pod), for nothing when the file is a deck."""
    try:
        if _warm_enabled() and _WARM_DBANK.running():
            return _WARM_DBANK.slide_deck(file_path, conversion_id, timeout_seconds)
        return _run_converter_with_timeout(file_path, conversion_id, "slide-check", timeout_seconds,
                                           _target=_slide_deck_target)
    except ConversionCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 — a precheck fault must not cost a document
        logger.warning("slide-deck precheck failed for %s: %s", file_path, exc)
        return None


def _run_converter_with_timeout(
    file_path: str,
    conversion_id: str,
    converter_type: str,
    timeout_seconds: int,
    do_ocr: bool = False,
    do_table_structure: bool = True,
    *,
    llm_connector: dict | None = None,
    _target=None,
) -> dict:
    """Run a conversion in a separate process with a hard timeout.

    Args:
        file_path: Path to file to convert.
        conversion_id: Used for log correlation.
        converter_type: docling | pymupdf | markitdown | vlm | dbank | excel | slides.
            A detected slide deck on the dbank lane is rerouted to slides.
        timeout_seconds: Hard wall-clock limit; process is killed if exceeded.
        do_ocr: Forwarded to the docling pipeline. Caller decides — there is no
            implicit env lookup here, so the parent's OTel attributes and the
            subprocess always see the same value.
        do_table_structure: Enable table structure extraction (4x slower).
        _target: Test hook; defaults to `_convert_in_subprocess`.

    Why we drain the queue before joining: a child that put() a large payload
    (multi-MB markdown) blocks until the OS pipe is drained. If we join() first
    we deadlock until the timeout, then kill a process that actually succeeded.
    Reading from the queue first unblocks the put and lets the child exit.
    """
    # dbank is a PDF pipeline (page-by-page PDF surgery + a Hebrew page filter).
    # Handed a Word/PowerPoint/HTML/CSV/text file it failed ("source or target not
    # a PDF") or, for English, returned nothing. Those take the docling route, the
    # same result the docling option gives. Images stay: dbank reads them through
    # the VLM.
    if converter_type == "dbank" and _dbank_reads_natively(file_path) is False:
        logger.info("[%s] dbank: not a PDF or image — converting with docling", conversion_id)
        converter_type = "docling"

    # Precheck on the dbank lane only: a presentation deck saved as PDF would have
    # its non-Hebrew slides dropped and its maps/diagrams reduced to a one-line
    # alt text, so a detected deck goes to the slides converter (VLM per slide).
    # docling and every other converter are deliberately left as they are.
    # A precheck error never blocks the dbank path.
    if converter_type == "dbank":
        reason = _slide_deck_reason(file_path, conversion_id, timeout_seconds)
        if reason:
            logger.info("[%s] slide deck detected (%s) — routing to the slides converter",
                        conversion_id, reason)
            converter_type = "slides"

    # Warm path for docling: reuse one long-lived converter instead of reloading
    # the models per job (turns a ~14s/job cold start into ~1s). Skipped when a
    # test injects `_target`, or when explicitly disabled via DOCLING_WARM_WORKER.
    if _target is None and _warm_enabled() and (converter_type == "docling" or not converter_type):
        _stop_other_warm(_WARM_DOCLING)
        try:
            return _WARM_DOCLING.convert(
                file_path, conversion_id, do_ocr, do_table_structure, timeout_seconds,
                llm_connector)
        finally:
            _enforce_warm_budget(_WARM_DOCLING)

    # dbank keeps its own long-lived worker so its docling (~8s) + VLM client are
    # built once and reused across documents, not per job.
    if _target is None and _warm_enabled() and converter_type == "dbank":
        _stop_other_warm(_WARM_DBANK)
        try:
            return _WARM_DBANK.convert(file_path, conversion_id, timeout_seconds, llm_connector)
        finally:
            _enforce_warm_budget(_WARM_DBANK)

    # vlm and slides render every page at 300 DPI in a fresh subprocess, and pymupdf
    # reached 1.9 GB on a 164-page PDF; the warm children (docling is pre-warmed,
    # ~1 GB) would sit idle beside them. The light converters (excel, markitdown)
    # leave them: unloading docling for a spreadsheet would cost the next PDF a cold
    # start for nothing.
    if _target is None and converter_type in ("vlm", "slides", "pymupdf"):
        _stop_other_warm(None)

    target = _target or _convert_in_subprocess
    result_queue = multiprocessing.Queue()
    # Closed and dropped on every way out: a raised error's traceback keeps this
    # frame, and the queue in it, alive until a garbage collection — which could
    # run inside the resource tracker's ensure_running (the next process start)
    # and free the queue's semaphores there ("ResourceTracker called reentrantly").
    try:
        process = multiprocessing.Process(
            target=target,
            args=(file_path, converter_type, do_ocr, result_queue, do_table_structure),
            # Only when sent: test targets keep the five-argument signature.
            kwargs={"llm_connector": llm_connector} if llm_connector else {},
        )
        process.start()

        # Drain the queue first; poll so we can also notice early subprocess death.
        watch = _ProgressWatch(process.pid, timeout_seconds)
        item = None
        cut = None
        while True:
            try:
                item = result_queue.get(timeout=watch.slice())
                break
            except queue_module.Empty:
                if not process.is_alive():
                    # Crashed / killed without producing a result.
                    break
                # The non-docling converters (vlm, markitdown, excel, pymupdf) run
                # here. Easy to overlook, and overlooking it would mean cancel
                # silently doing nothing for every converter except docling.
                if is_cancelled(conversion_id):
                    logger.info("[%s] Cancelled mid-conversion; terminating subprocess",
                                conversion_id)
                    process.terminate()
                    process.join(timeout=5)
                    if process.is_alive():
                        process.kill()
                        process.join()
                    raise ConversionCancelled(
                        f"conversion {conversion_id} was cancelled")
                cut = watch.check()
                if cut:
                    break
                over = _over_memory_guard(process)
                if over:
                    process.terminate()
                    process.join(timeout=5)
                    if process.is_alive():
                        process.kill()
                        process.join()
                    raise _memory_cut_error(conversion_id, converter_type or "docling", over)

        if item is None:
            if process.is_alive():
                logger.warning(
                    f"[{conversion_id}] Conversion {cut} — terminating process..."
                )
                process.terminate()
                process.join(timeout=5)
                if process.is_alive():
                    process.kill()
                    process.join()
                if cut == "stalled":
                    raise TimeoutError(
                        "Conversion stalled: no progress (no CPU activity) for "
                        f"{int(watch.stall_seconds)}s and was terminated")
                raise TimeoutError(
                    f"Conversion exceeded {timeout_seconds}s timeout and was terminated"
                )
            # Process exited without producing a result — surface the exit code.
            process.join(timeout=1)
            raise Exception(
                f"Conversion process exited (code={process.exitcode}) without producing a result"
            )

        # Got a result; let the child exit cleanly.
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()

        if item[0] == "error":
            raise Exception(_job_error(conversion_id, file_path, item))
        return item[1]
    finally:
        result_queue.close()
        result_queue.join_thread()
        del result_queue


def _job_error(conversion_id: str, file_path: str, item: tuple) -> str:
    """Log a child's ("error", message, traceback) in full and return the message,
    with the real cause added when docling only said it could not open the file.

    The warm workers used to raise the bare message and drop the traceback, and
    docling's message names no cause — a failed Word file left nothing to act on."""
    from app.converters.office_diagnose import is_load_failure, load_failure_cause

    error_msg = item[1]
    traceback_info = item[2] if len(item) > 2 else ""
    if is_load_failure(error_msg):
        cause = load_failure_cause(file_path)
        if cause:
            error_msg = f"{error_msg} — cause: {cause}"
    logger.error(f"[{conversion_id}] Subprocess error:\n{error_msg}\n{traceback_info}")
    return error_msg


def _output_identity(file_path: str, converter_type: str) -> tuple[str, str]:
    """(source_md5, output_id) for one conversion.

    The output is named `<output_id>.md`: md5 of the source bytes plus everything
    that shapes the markdown (converter and its OCR/table switches). Internal only —
    the directory is flat and shared by every space and system, and `<stem>.md` let
    report.pdf / report.docx, or one name in two spaces, overwrite each other. Same
    bytes + same settings → same name, so a re-conversion rewrites its own file.
    The original name lives in the file's frontmatter (`source_file`).
    """
    digest = hashlib.md5(usedforsecurity=False)
    with open(file_path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    source_md5 = digest.hexdigest()
    settings_key = f"{converter_type}|ocr={_read_do_ocr()}|tables={_read_do_table_structure()}"
    output_id = hashlib.md5(f"{source_md5}|{settings_key}".encode(), usedforsecurity=False).hexdigest()
    return source_md5, output_id


def _convert_with_docling(file_path: str, conversion_id: str, result_sender_socket,
                          source_name: str | None = None, llm_connector: dict | None = None):
    """
    Docling conversion with timeout protection via multiprocessing.
    """
    file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0

    with tracer.start_as_current_span("convert_file") as span:
        span.set_attribute("conversion.id", conversion_id)
        span.set_attribute("file.path", file_path)
        span.set_attribute("file.size_bytes", file_size)
        span.set_attribute("file.name", Path(file_path).name)
        span.set_attribute("converter_type", "docling")

        logger.info(f"[{conversion_id}] Received conversion task for: {file_path}")
        result_sender_socket.send_json(
            {"conversion_id": conversion_id, "status": "processing"}
        )

        try:
            # Use file path as-is - API and worker share same filesystem view
            if not os.path.exists(file_path):
                error_msg = f"File not found: {file_path}"
                logger.error(f"[{conversion_id}] {error_msg}")
                span.set_attribute("error", True)
                span.set_attribute("error.message", error_msg)
                result_sender_socket.send_json(
                    {"conversion_id": conversion_id, "status": "failed", "error": error_msg}
                )
                return
            
            # Write converted files to shared cache directory on the mounted volume.
            converted_dir = get_converted_files_dir()

            # Internal name: <md5 of bytes + settings>.md — see _output_identity.
            source_md5, output_id = _output_identity(file_path, "docling")
            converted_file_path = converted_dir / f"{output_id}.md"
            span.set_attribute("output.path", str(converted_file_path))
            
            logger.info(f"[{conversion_id}] Converting: {file_path} -> {converted_file_path}")

            do_ocr = _read_do_ocr()
            do_table_structure = _read_do_table_structure()
            CONVERSION_TIMEOUT_SECONDS = _read_timeout_seconds()
            
            # Log config for debugging
            logger.info(f"[{conversion_id}] Docling config: OCR={do_ocr}, Tables={do_table_structure}, "
                        f"Timeout={CONVERSION_TIMEOUT_SECONDS or 'none'}s, "
                        f"stall={os.getenv('DOCLING_STALL_SECONDS', '600')}s")
            
            span.set_attribute("docling.timeout_seconds", CONVERSION_TIMEOUT_SECONDS)
            span.set_attribute("docling.ocr_enabled", do_ocr)
            span.set_attribute("docling.table_structure_enabled", do_table_structure)

            # ── Docling conversion span ──────────────────────────────────
            with tracer.start_as_current_span("docling.convert") as docling_span:
                docling_span.set_attribute("file.path", file_path)
                docling_span.set_attribute("ocr_enabled", do_ocr)
                docling_span.set_attribute("table_structure_enabled", do_table_structure)

                try:
                    result_data = _run_converter_with_timeout(
                        file_path=file_path,
                        conversion_id=conversion_id,
                        converter_type="docling",
                        timeout_seconds=CONVERSION_TIMEOUT_SECONDS,
                        do_ocr=do_ocr,
                        do_table_structure=do_table_structure,
                        llm_connector=llm_connector,
                    )
                    
                    markdown_content = result_data["markdown"]
                    num_pages = result_data["num_pages"]
                    doc_name = result_data["doc_name"]
                    doc_origin = result_data["doc_origin"]
                    
                    docling_span.set_attribute("document.num_pages", num_pages)
                    span.set_attribute("document.num_pages", num_pages)
                    logger.info(f"[{conversion_id}] Docling converted {num_pages} pages")
                    
                except ConversionCancelled:
                    # Not a failure of the document — reporting it as one would
                    # spend a retry attempt and show an error for something the
                    # operator asked for.
                    logger.info(f"[{conversion_id}] Conversion cancelled")
                    span.set_attribute("cancelled", True)
                    result_sender_socket.send_json({
                        "conversion_id": conversion_id,
                        "status": "cancelled",
                    })
                    return
                except TimeoutError as e:
                    error_msg = str(e)
                    logger.error(f"[{conversion_id}] {error_msg}")
                    docling_span.set_attribute("error", True)
                    docling_span.set_attribute("error.message", error_msg)
                    span.set_attribute("error", True)
                    result_sender_socket.send_json({
                        "conversion_id": conversion_id,
                        "status": "failed",
                        "error": error_msg
                    })
                    return
                except Exception as e:
                    logger.error(f"[{conversion_id}] Conversion error: {e}")
                    docling_span.record_exception(e)
                    docling_span.set_attribute("error", True)
                    span.set_attribute("error", True)
                    result_sender_socket.send_json({
                        "conversion_id": conversion_id,
                        "status": "failed",
                        "error": str(e)
                    })
                    return
            
            # Clean markdown content to handle anomalies
            markdown_content = _clean_markdown_content(markdown_content)
            span.set_attribute("output.markdown_length", len(markdown_content))

            # ── File write span ──────────────────────────────────────────
            with tracer.start_as_current_span("write_output") as write_span:
                write_span.set_attribute("output.path", str(converted_file_path))

                # Create metadata
                metadata = {
                    # The ORIGINAL name: templates and the evaluator take a result's
                    # source from this key, so it must never be the internal name.
                    "source_file": source_name or Path(file_path).name,
                    "source_md5": source_md5,
                    "output_id": output_id,
                    "conversion_id": conversion_id,
                    "conversion_date": datetime.now().isoformat(),
                    "docling_name": doc_name,
                    "docling_origin": doc_origin,
                    "docling_num_pages": num_pages,
                }

                # Create a frontmatter Post
                post = frontmatter.Post(markdown_content)
                post.metadata = metadata

                # Save the converted file atomically
                tmp_file_path = converted_file_path.with_name(
                    f"{converted_file_path.name}.tmp_{uuid.uuid4().hex}"
                )
                with open(tmp_file_path, "w", encoding='utf-8', errors='replace') as f:
                    f.write(frontmatter.dumps(post))
                os.replace(tmp_file_path, converted_file_path)

            result_sender_socket.send_json(
                {"conversion_id": conversion_id, "status": "completed",
                 "output_file": converted_file_path.name}
            )
            logger.info(f"[{conversion_id}] Successfully converted to {converted_file_path}")

        except Exception as e:
            logger.error(f"[{conversion_id}] Conversion failed: {e}", exc_info=True)
            try:
                span.record_exception(e)
                span.set_attribute("error", True)
            except Exception:
                pass
            result_sender_socket.send_json(
                {"conversion_id": conversion_id, "status": "failed", "error": str(e)}
            )


def _fail_conversion(conversion_id: str, result_sender_socket, error: str) -> None:
    """Report a conversion that could not start. Same shape the converters emit, so
    the polling client's existing failure path handles it unchanged."""
    logger.error("[%s] %s", conversion_id, error)
    result_sender_socket.send_json(
        {"conversion_id": conversion_id, "status": "failed", "error": error}
    )


def convert_file_to_markdown(file_path: str, conversion_id: str, result_sender_socket,
                             converter_type: str = "docling", source_name: str | None = None,
                             llm_connector: dict | None = None):
    """
    Routing proxy that delegates Docling tasks to strict insulation or dynamically uses other plugins.
    """
    if converter_type == "docling" or not converter_type:
        return _convert_with_docling(file_path, conversion_id, result_sender_socket, source_name,
                                     llm_connector)
        
    # Use PyMuPDF, MarkItDown, VLM, etc plugin with timeout protection
    file_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0

    with tracer.start_as_current_span("convert_file") as span:
        span.set_attribute("conversion.id", conversion_id)
        span.set_attribute("file.path", file_path)
        span.set_attribute("file.size_bytes", file_size)
        span.set_attribute("file.name", Path(file_path).name)
        span.set_attribute("converter_type", converter_type)

        logger.info(f"[{conversion_id}] Received conversion task for: {file_path} using {converter_type}")
        result_sender_socket.send_json(
            {"conversion_id": conversion_id, "status": "processing"}
        )

        try:
            if not os.path.exists(file_path):
                error_msg = f"File not found: {file_path}"
                result_sender_socket.send_json({"conversion_id": conversion_id, "status": "failed", "error": error_msg})
                return
            
            converted_dir = get_converted_files_dir()
            # Internal name — see _output_identity.
            source_md5, output_id = _output_identity(file_path, converter_type)
            converted_file_path = converted_dir / f"{output_id}.md"
            span.set_attribute("output.path", str(converted_file_path))
            
            CONVERSION_TIMEOUT_SECONDS = _read_timeout_seconds()
            span.set_attribute("converter.timeout_seconds", CONVERSION_TIMEOUT_SECONDS)

            with tracer.start_as_current_span("converter.convert") as converter_span:
                converter_span.set_attribute("converter_type", converter_type)

                try:
                    result_data = _run_converter_with_timeout(
                        file_path=file_path,
                        conversion_id=conversion_id,
                        converter_type=converter_type,
                        timeout_seconds=CONVERSION_TIMEOUT_SECONDS,
                        llm_connector=llm_connector,
                    )
                    
                    markdown_content = result_data["markdown"]
                    num_pages = result_data.get("num_pages", 0)
                    converter_span.set_attribute("document.num_pages", num_pages)
                    
                except ConversionCancelled:
                    logger.info(f"[{conversion_id}] Conversion cancelled")
                    span.set_attribute("cancelled", True)
                    result_sender_socket.send_json({
                        "conversion_id": conversion_id,
                        "status": "cancelled",
                    })
                    return
                except TimeoutError as e:
                    error_msg = f"{converter_type} conversion: {str(e)}"
                    logger.error(f"[{conversion_id}] {error_msg}")
                    converter_span.set_attribute("error", True)
                    converter_span.set_attribute("error.message", error_msg)
                    result_sender_socket.send_json({
                        "conversion_id": conversion_id,
                        "status": "failed",
                        "error": error_msg
                    })
                    return

            markdown_content = _clean_markdown_content(markdown_content)
            span.set_attribute("output.markdown_length", len(markdown_content))

            with tracer.start_as_current_span("write_output") as write_span:
                write_span.set_attribute("output.path", str(converted_file_path))
                
                metadata = {
                    # The ORIGINAL name — see _convert_with_docling.
                    "source_file": source_name or Path(file_path).name,
                    "source_md5": source_md5,
                    "output_id": output_id,
                    "conversion_id": conversion_id,
                    "conversion_date": datetime.now().isoformat(),
                    "converter_used": converter_type,
                    "num_pages": num_pages
                }
                post = frontmatter.Post(markdown_content)
                post.metadata = metadata

                # Save the converted file atomically
                tmp_file_path = converted_file_path.with_name(
                    f"{converted_file_path.name}.tmp_{uuid.uuid4().hex}"
                )
                with open(tmp_file_path, "w", encoding='utf-8', errors='replace') as f:
                    f.write(frontmatter.dumps(post))
                os.replace(tmp_file_path, converted_file_path)

            result_sender_socket.send_json({"conversion_id": conversion_id, "status": "completed",
                                            "output_file": converted_file_path.name})
            logger.info(f"[{conversion_id}] Successfully converted via {converter_type} to {converted_file_path}")

        except Exception as e:
            logger.error(f"[{conversion_id}] Conversion via {converter_type} failed: {e}", exc_info=True)
            try:
                span.record_exception(e)
                span.set_attribute("error", True)
            except Exception:
                pass
            result_sender_socket.send_json({"conversion_id": conversion_id, "status": "failed", "error": str(e)})


def chunk_file(file_path: str, chunk_id: str, result_sender_socket, chunker_type: str = "docling_hybrid", params: dict = None):
    """Handle a chunking task delivered via the convert worker's PUSH queue.

    Result is sent back on result_sender_socket (5556) with type='chunk',
    matching the existing HTTP /chunk-async + status-polling flow in
    app/api/main.py. For synchronous REQ/REP ingest (the v2 indexer path),
    use chunk_server.py instead — it bypasses the convert queue entirely.
    """
    params = params or {}
    result_socket = result_sender_socket

    with tracer.start_as_current_span("chunk_file") as span:
        span.set_attribute("chunk.id", chunk_id)
        span.set_attribute("file.path", file_path)
        span.set_attribute("file.name", Path(file_path).name)
        span.set_attribute("chunker_type", chunker_type)

        logger.info(f"[{chunk_id}] Received chunking task for: {file_path} using {chunker_type}")

        result_socket.send_json({
            "chunk_id": chunk_id,
            "status": "processing",
            "type": "chunk"
        })
        
        try:
            if not os.path.exists(file_path):
                error_msg = f"File not found: {file_path}"
                result_socket.send_json({
                    "chunk_id": chunk_id,
                    "status": "failed",
                    "error": error_msg,
                    "type": "chunk"
                })
                return
            
            # Get chunker from registry
            from app.registry import registry
            chunker = registry.get_chunker(chunker_type)
            
            if chunker is None:
                error_msg = f"Unknown chunker type: {chunker_type}"
                result_socket.send_json({
                    "chunk_id": chunk_id,
                    "status": "failed",
                    "error": error_msg,
                    "type": "chunk"
                })
                return
            
            with tracer.start_as_current_span("chunker.chunk") as chunker_span:
                chunker_span.set_attribute("chunker_type", chunker_type)
                chunker_span.set_attribute("params", json.dumps(params))
                
                # Chunk the file (PDF → chunks directly)
                chunks = chunker.chunk(file_path, params)
                
                chunker_span.set_attribute("chunks.count", len(chunks))
            
            result_socket.send_json({
                "chunk_id": chunk_id,
                "status": "completed",
                "chunks": chunks,
                "type": "chunk"
            })
            logger.info(f"[{chunk_id}] Successfully chunked {file_path} into {len(chunks)} chunks")
            
        except Exception as e:
            logger.error(f"[{chunk_id}] Chunking failed: {e}", exc_info=True)
            try:
                span.record_exception(e)
                span.set_attribute("error", True)
            except Exception:
                pass
            result_socket.send_json({
                "chunk_id": chunk_id,
                "status": "failed",
                "error": str(e),
                "type": "chunk"
            })


def main():
    parser = argparse.ArgumentParser(description="ZeroMQ worker for file conversion and chunking.")
    parser.add_argument("--host", type=str, default=None, help="ZeroMQ host (overrides auto-detection)")
    args = parser.parse_args()
    
    # Use CLI arg, or fall back to settings (which auto-detects)
    host = args.host if args.host else settings.ZEROMQ_HOST

    logger.info(f"Worker connecting to ZeroMQ host: {host}")
    logger.info(f"Task port: {settings.ZMQ_TASK_PORT}, Result port: {settings.ZMQ_RESULT_PORT}")

    context = zmq.Context()
    # DEALER: this worker asks for tasks one at a time (see app/dispatch.py).
    task_receiver_socket = apply_keepalive(context.socket(zmq.DEALER))
    task_receiver_socket.setsockopt(zmq.LINGER, 0)
    task_receiver_socket.connect(f"tcp://{host}:{settings.ZMQ_TASK_PORT}")
    result_address = f"tcp://{host}:{settings.ZMQ_RESULT_PORT}"
    result_sender_socket = apply_keepalive(context.socket(zmq.PUSH))
    result_sender_socket.connect(result_address)
    worker_id = f"{socket.gethostname()}-{os.getpid()}"

    # Pre-warm the docling models at startup so the FIRST real conversion is
    # already fast (otherwise the first request pays the one-time ~12s load).
    if _warm_enabled():
        try:
            _WARM_DOCLING.ensure_started(_read_do_ocr(), _read_do_table_structure())
        except Exception as e:
            logger.warning("Docling pre-warm failed (will warm lazily on first job): %s", e)

    heartbeat: list = [None]
    try:
        _serve(context, task_receiver_socket, result_sender_socket,
               result_address, worker_id, heartbeat)
    finally:
        if heartbeat[0] is not None:
            heartbeat[0].stop()


def _next_task(task_receiver_socket, worker_id: str, finished):
    """Say "ready" and wait for one task.

    Repeated every WORKER_READY_INTERVAL_SECONDS while idle, so the API knows an
    idle worker is alive — and learns about it again after either side restarts.
    ``finished`` names the task just completed, which is what frees this worker
    in the dispatcher.
    """
    ready = json.dumps({"type": "ready", "worker_id": worker_id, "finished": finished})
    while True:
        task_receiver_socket.send_string(ready)
        if task_receiver_socket.poll(int(settings.WORKER_READY_INTERVAL_SECONDS * 1000)):
            return json.loads(task_receiver_socket.recv_string())


class _Heartbeat(threading.Thread):
    """Tells the API every WORKER_READY_INTERVAL_SECONDS that *job_id* is still
    being worked on. Silence past JOB_SILENCE_SECONDS is how the API learns this
    worker died mid-task. Its own socket: ZeroMQ sockets are not thread-safe."""

    def __init__(self, context, address: str, worker_id: str, job_id):
        super().__init__(daemon=True)
        self._context, self._address = context, address
        self._beat = {"type": "heartbeat", "worker_id": worker_id, "job_id": job_id}
        self._stopped = threading.Event()

    def run(self):
        sock = apply_keepalive(self._context.socket(zmq.PUSH))
        sock.setsockopt(zmq.LINGER, 0)
        sock.connect(self._address)
        try:
            while not self._stopped.wait(settings.WORKER_READY_INTERVAL_SECONDS):
                try:
                    counter = getattr(_WARM_DOCLING, "pages_done", None)
                    beat = dict(self._beat, pages_done=counter.value) if counter is not None else self._beat
                    sock.send_json(beat, zmq.NOBLOCK)
                except zmq.Again:
                    pass  # link down; the API's watchdog is what reports that
        finally:
            sock.close()

    def stop(self):
        self._stopped.set()


def _serve(context, task_receiver_socket, result_sender_socket, result_address,
           worker_id, heartbeat):
    finished = None
    while True:
        if heartbeat[0] is not None:
            heartbeat[0].stop()
        task = _next_task(task_receiver_socket, worker_id, finished)
        finished = task.get("chunk_id") or task.get("conversion_id") or task.get("layout_id")
        # Continue the caller's trace. An explicit empty base, or a task without one
        # would join the previous task's.
        otel_context.attach(propagate.extract(task.get("trace") or {}, context=otel_context.Context()))
        heartbeat[0] = _Heartbeat(context, result_address, worker_id, finished)
        heartbeat[0].start()
        try:
            task_type = task.get("type", "convert")  # Default: convert
        
            if task_type == "convert":
                # Existing conversion flow
                conversion_id = task["conversion_id"]
                file_path = task.get("file_path")
                file_key = task.get("file_key")
                converter_type = task.get("converter_type", "docling")
                # The caller's LLM connector for VLM calls (see vlm_lane). Holds a token:
                # passed down, never logged. Only when sent, so a job without one is
                # called exactly as before.
                lane = {"llm_connector": task["llm_connector"]} if task.get("llm_connector") else {}
                # Skip work nobody is waiting for. A cancelled batch of 300 files has
                # almost all of them still queued, and converting them costs the same
                # as converting wanted ones — this is where the reclaimed compute is.
                # Checked HERE, before the converter is touched, so it costs one stat.
                if is_cancelled(conversion_id):
                    logger.info("[%s] Cancelled before it started; skipping %s",
                                conversion_id, file_key or file_path)
                    result_sender_socket.send_json(
                        {"conversion_id": conversion_id, "status": "cancelled"}
                    )
                    continue
                if file_key:
                    # The converters need a real file on disk — docling and PyMuPDF both
                    # take a path — so an object is staged locally for the duration of
                    # the conversion and removed after. On the pvc backend materialize
                    # yields the mounted file itself, so this costs nothing there.
                    from app import storage

                    store = storage.file_store()
                    if store is None:
                        _fail_conversion(
                            conversion_id, result_sender_socket,
                            "storage keys unavailable in this build",
                        )
                        continue
                    try:
                        with store.materialize(file_key) as local:
                            convert_file_to_markdown(
                                str(local), conversion_id, result_sender_socket,
                                converter_type, source_name=os.path.basename(file_key), **lane,
                            )
                    except FileNotFoundError:
                        _fail_conversion(
                            conversion_id, result_sender_socket,
                            f"no object at key {file_key}",
                        )
                else:
                    convert_file_to_markdown(
                        file_path, conversion_id, result_sender_socket, converter_type, **lane,
                    )
            elif task_type == "chunk":
                # Chunking via HTTP /chunk-async flow. Synchronous REQ/REP ingest
                # uses chunk_server.py (port 5557) instead.
                chunk_id = task["chunk_id"]
                file_path = task["file_path"]
                chunker_type = task.get("chunker", "docling_hybrid")
                params = task.get("params", {})
                chunk_file(file_path, chunk_id, result_sender_socket, chunker_type, params)
            elif task_type == "layout":
                _layout_task(task, result_sender_socket)
            else:
                logger.error(f"Unknown task type: {task_type}")
                # Send error response (need an ID field)
                task_id = task.get("chunk_id") or task.get("conversion_id") or "unknown"
                result_sender_socket.send_json({
                    "task_id": task_id,
                    "status": "failed",
                    "error": f"Unknown task type: {task_type}"
                })
        except Exception as e:  # noqa: BLE001 — one bad task must not end the worker
            # Anything not handled above (a storage error while staging the file, a
            # malformed task, a send that failed): fail this task and keep serving.
            # Leaving the loop ended the worker, the job sat "processing" until the
            # dispatcher's requeue, and the same error repeated on the next worker.
            logger.exception("[%s] task failed outside the converter", finished)
            try:
                if task.get("type", "convert") == "convert" and task.get("conversion_id"):
                    _fail_conversion(task["conversion_id"], result_sender_socket,
                                     f"worker error: {e}")
                elif task.get("type") == "layout":
                    result_sender_socket.send_json({"type": "layout", "layout_id": task.get("layout_id"),
                                                    "status": "failed", "error": f"worker error: {e}"})
                else:
                    # type=chunk: the API applies a chunk result only with it
                    # (_apply_result); without it the caller waited for the watchdog.
                    result_sender_socket.send_json({"task_id": finished or "unknown",
                                                    "chunk_id": task.get("chunk_id"),
                                                    "status": "failed",
                                                    "error": f"worker error: {e}",
                                                    "type": "chunk"})
            except Exception:  # noqa: BLE001 — the socket itself is gone; the
                logger.exception("could not report the failed task")  # watchdog requeues

if __name__ == "__main__":
    # Required for multiprocessing on some platforms
    multiprocessing.set_start_method('spawn', force=True)
    main()
