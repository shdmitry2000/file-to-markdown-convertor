"""One health interface for every module.

    GET|HEAD /health/live   liveness + startup probes: the process answers. Touches nothing.
    GET|HEAD /health/ready  readiness probe: the module's own checks, run in parallel, each
                            bounded by PROBE_TIMEOUT_SECONDS; 503 when one fails.
    GET      /health/info   for the Health page, never a probe: identity, uptime and the
                            module's own details (markdown: workers and queue; evaluator: KEK).

Both answer ``start``: how this container started — first_start, upgraded, redeployed,
restarted (an orderly stop, e.g. a liveness kill answered by SIGTERM) or crashed (no
orderly stop: OOM kill, a crash, a failed startup). It comes from a per-pod record on the
project volume, because a pod cannot ask the cluster why it restarted (OCP grants no such
permission) and an OOM kill leaves no log line of its own. Each start writes one ``module.<kind>`` log event.

The old /health and /health/detailed were removed in 1.7.7: probe /health/live and /health/ready.

    install_health(app, "wiki-index", version=VERSION, checks={"project_data": project_data})

A check is ``async () -> bool``. Raising ``NotReady(code)`` (or any exception) also means
not ready; ``codes`` on /health/ready then names the failure CATEGORY (auth_failed,
unreachable, ...), never a host or a message — the answer is public. The log gets the
error itself, one line when a check starts failing, fails for another reason, or passes again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional

from fastapi.responses import JSONResponse

from shared import timeouts

logger = logging.getLogger(__name__)

Check = Callable[[], Awaitable[bool]]
BEAT_SECONDS = 30
KEEP_SECONDS = 7 * 86400
#: How a container started; each logs ``module.<kind>`` (unknown: no volume, no event).
START_KINDS = ("first_start", "upgraded", "redeployed", "restarted", "crashed")
_STARTED = time.monotonic()


def install_health(app, service: str, *, version: Optional[str] = None,
                   checks: Optional[dict[str, Check]] = None, extra: Optional[dict] = None,
                   report_only: tuple[str, ...] = (),
                   info: Optional[Callable[[], Awaitable[dict]]] = None) -> dict:
    """Add /health/live, /health/ready and /health/info to ``app``.
    ``extra`` joins every body (templates: system_id); ``info`` adds the module's details
    to /health/info only. A failing check named in ``report_only`` is run, logged and shown
    in ``checks`` and ``codes``, but the module stays ready.
    The start record is made when the app's lifespan starts (see _with_start_record)."""
    version = version or getattr(app, "version", None)
    checks = checks or {}
    pod = _pod()
    ident = {"service": service, "version": version, "pod": pod,
             "start": {"kind": "unknown", "pod": pod, "started_at": _now()}, **(extra or {})}
    app.router.lifespan_context = _with_start_record(app.router.lifespan_context, service, version, ident)

    @app.api_route("/health/live", methods=["GET", "HEAD"], tags=["health"])
    async def health_live():
        return {"status": "alive", **ident}

    @app.api_route("/health/ready", methods=["GET", "HEAD"], tags=["health"])
    async def health_ready():
        _, results, codes = await evaluate(checks)
        ok = all(passed for name, passed in results.items() if name not in report_only)
        return JSONResponse({"status": "ready" if ok else "not_ready", **ident, "checks": results,
                             "codes": codes}, status_code=200 if ok else 503)

    @app.get("/health/info", tags=["health"])
    async def health_info():
        return {"status": "alive", **ident, "port": int(os.getenv("PORT", "8000")), "uptime_seconds": uptime_seconds(),
                **(await info() if info else {})}

    app.state.health = ident
    return ident


def _with_start_record(inner, service: str, version: Optional[str], ident: dict):
    """The record is written before the module's own startup, so a startup that fails
    leaves clean=False (the next start reads "crashed"); the event is logged after it, once
    the module has set up its logging; clean=True only after an orderly shutdown."""

    @asynccontextmanager
    async def lifespan(app):
        start, clean_exit, fresh = await asyncio.to_thread(record_start, service, version)  # volume I/O
        ident["start"] = start
        async with inner(app) as state:
            if fresh:
                _log_start(service, version, start)
            yield state
        clean_exit()

    return lifespan


def uptime_seconds() -> int:
    return int(time.monotonic() - _STARTED)


class SharedResult:
    """Callers within ``seconds`` share one run of the work: those that arrive while it runs
    wait for it, later ones reuse its result. A flood of anonymous probes then costs one
    database connection (or one fan-out) per window, never one per request."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.at = -seconds
        self.result: tuple = (None, None)
        self.task: Optional[asyncio.Task] = None

    async def __call__(self, work: Callable[[], Awaitable]):
        if time.monotonic() - self.at >= self.seconds:
            loop = asyncio.get_running_loop()
            if self.task is None or self.task.get_loop() is not loop:
                self.task = loop.create_task(self._run(work))
            await asyncio.shield(self.task)  # a caller's timeout must not cancel the shared run
        value, error = self.result
        if error is not None:
            raise error
        return value

    async def _run(self, work) -> None:
        try:
            self.result = (await work(), None)
        except Exception as exc:  # noqa: BLE001 — handed to every waiting caller
            self.result = (None, exc)
        self.at, self.task = time.monotonic(), None


class NotReady(Exception):
    """A check's way to say not ready with a failure category. ``detail`` goes to the log only."""

    def __init__(self, code: str, detail: Optional[str] = None):
        super().__init__(detail or code)
        self.code = code


#: The checks failing now and their code, so that each change is logged once, not every probe.
_failing: dict[str, str] = {}


def _log_change(name: str, code: Optional[str], exc: Optional[BaseException]) -> None:
    previous = _failing.get(name)
    if code == previous:
        return
    if code is None:
        del _failing[name]
        logger.warning("health check %s passes again (was: %s)", name, previous)
        return
    _failing[name] = code
    logger.warning("health check %s FAILED: %s%s", name, code,
                   f" ({type(exc).__name__}: {exc})" if exc is not None else "")


async def evaluate(checks: dict[str, Check]) -> tuple[bool, dict[str, bool], dict[str, str]]:
    """Run every check in parallel, each bounded by PROBE_TIMEOUT_SECONDS.
    Returns (all ok, {name: ok}, {name: failure category} for the failed ones)."""

    async def run(name: str, check: Check) -> Optional[str]:
        code, error = await attempt(check)
        _log_change(name, code, error)
        return code

    async def attempt(check: Check) -> tuple[Optional[str], Optional[BaseException]]:
        try:
            return (None if await asyncio.wait_for(check(), timeouts.probe()) else "failed"), None
        except NotReady as exc:
            return exc.code, exc
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if check is database:   # the timeout cancels database(), so it cannot note the outage itself
                _note_database(False, "timeout")
            return failure_code(exc), exc
        except Exception as exc:  # noqa: BLE001 — a failing check is "not ready", never a 500
            return failure_code(exc), exc

    failed = dict(zip(checks, await asyncio.gather(*(run(n, c) for n, c in checks.items()))))
    results = {name: code is None for name, code in failed.items()}
    return all(results.values()), results, {n: c for n, c in failed.items() if c}


async def wait_ready(checks: dict[str, Check], max_wait_seconds: float = 60) -> bool:
    """At startup: wait until the checks pass, at most ``max_wait_seconds``. Never fatal —
    a pod that starts NOT READY stays inspectable on /health/ready and recovers by itself.
    Stops early when Oracle refused the login: waiting cannot fix a password."""
    deadline = time.monotonic() + max_wait_seconds
    while True:
        ok, _, codes = await evaluate(checks)
        if ok:
            return True
        if time.monotonic() > deadline or str(codes.get("database", "")).startswith("auth_failed"):
            logger.error("starting NOT READY: %s (see GET /health/ready)", codes)
            return False
        await asyncio.sleep(2)


#: Failure categories. Coarse ON PURPOSE: each points at a different person — the chart,
#: the network, the DBA, the schema — and none names a host or a credential.
def failure_code(exc: BaseException) -> str:
    """Classify a failure by exception type or the driver's error CODE, never by prose.
    A wrapper that says nothing (preflight's PreflightFailure) yields to the error it wraps."""
    code = _code(exc)
    return failure_code(exc.__cause__) if code == "error" and exc.__cause__ is not None else code


def _code(exc: BaseException) -> str:
    text = str(exc)
    if type(exc).__name__ == "DsnUnresolvable" or "DPY-4027" in text or "DPY-4018" in text:
        return "dsn_unresolved"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    # ORA-01017 invalid credential; 28000/28051 locked; SQLSTATE 28P01/28000; Mongo 18.
    sqlstate, mongo = getattr(exc, "sqlstate", None), getattr(exc, "code", None)
    if (any(c in text for c in ("ORA-01017", "ORA-28000", "ORA-28051", "28P01", "InvalidPassword"))
            or sqlstate in ("28P01", "28000") or mongo == 18):
        return "auth_failed"
    # The login works but the grant is missing: ORA-01031, SQLSTATE 42501, Mongo 13.
    if "ORA-01031" in text or sqlstate == "42501" or mongo == 13:
        return "permission_denied"
    # ORA-00942 / SQLSTATE 42P01: table or view does not exist.
    if any(c in text for c in ("ORA-00942", "42P01", "UndefinedTable")):
        return "missing_object"
    # ORA-12541 no listener; 12170 timeout; DPY-6005 cannot connect; OSError covers sockets.
    if any(c in text for c in ("ORA-12541", "ORA-12170", "DPY-6005")) or isinstance(exc, OSError):
        return "unreachable"
    return "error"


# ---- common checks ---------------------------------------------------------------

async def project_data() -> bool:
    """The project-data volume is writable (an unset PROJECTS_BASE_PATH counts as fine)."""
    from shared.config_report import project_data_probe

    status, message = await asyncio.to_thread(project_data_probe)  # a hung mount must not stall the loop
    if status == "unhealthy":
        raise NotReady("failed", message)
    return True


_database_ok: Optional[bool] = None


async def database() -> bool:
    """The platform database answers. Oracle: no query while the login gate says serving
    (a query per probe per pod was load, and with a bad password a lockout strike each).
    Writes database.unavailable / database.recovered once per change, not per probe."""
    try:
        await _database()
    except Exception as exc:
        _note_database(False, exc.code if isinstance(exc, NotReady) else failure_code(exc))
        raise
    _note_database(True, None)
    return True


async def _database() -> None:
    if (os.getenv("RAG_BACKEND") or "").strip().lower() == "oracle":
        from shared.db.oracle import _gate

        st = _gate.status()
        if st["state"] == "ok":
            return
        if st["state"] == "down":
            raise NotReady(st["code"] or "error", st["ora"])
        # "probe": the gate has not passed, or traffic failed since: one real query decides.
    from shared.db.preflight import connectivity

    await _connectivity(connectivity)


#: One real connection per 5 s at most, however many probes arrive (they are anonymous).
_connectivity = SharedResult(5.0)


def _note_database(ok: bool, code: Optional[str]) -> None:
    global _database_ok
    previous, _database_ok = _database_ok, ok
    if ok == previous or (ok and previous is None):
        return
    from shared.log_events import log_event

    log_event("database.unavailable" if not ok else "database.recovered",
              outcome="failed" if not ok else "success", actor="system", target_type="database",
              target_id=os.getenv("RAG_BACKEND") or "unknown", code=None if ok else code)


async def markdown_api() -> bool:
    """markdown-api answers (MARKDOWN_API_URL). For diagnostics only: no module's
    readiness may depend on another module."""
    import httpx

    from shared.utils.tls import httpx_verify

    base = os.getenv("MARKDOWN_API_URL", "http://markdown-api:8000").rstrip("/")
    async with httpx.AsyncClient(timeout=timeouts.probe(), verify=httpx_verify()) as client:
        response = await client.get(f"{base}/health/live")
    return response.status_code == 200


# ---- start record ----------------------------------------------------------------

def record_start(service: str, version: Optional[str], base: Optional[str] = None):
    """Read the previous record of this pod/service, decide the start kind, write ours and
    keep it fresh. Returns (start, clean_exit, fresh): call clean_exit() at an orderly
    shutdown; fresh is False for a second worker process of the same container (its start
    is already logged). Never raises: without a writable volume the kind is "unknown"."""
    start = {"kind": "unknown", "pod": _pod(), "started_at": _now()}
    base = base if base is not None else os.getenv("PROJECTS_BASE_PATH")
    if not base:
        return start, lambda: None, False
    folder = Path(base) / ".health" / service
    path = folder / f"{start['pod']}.json"
    container = _container_id()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        previous = _read(path)
        if previous.get("container") == container:  # another worker process of this container
            return previous["start"], lambda: None, False  # the first process keeps the record fresh
        start.update(_kind(previous, _newest_other(folder, path, version), version))
        _write(path, _record(version, container, start, clean=False))
        _prune(folder)
    except OSError as exc:
        logger.warning("health: no start record in %s: %s", folder, exc)
        return start, lambda: None, False
    return start, _keep_fresh(path, version, container, start), True


def _pod() -> str:
    return os.getenv("HOSTNAME") or socket.gethostname()


def _kind(previous: dict, other: dict, version: Optional[str]) -> dict:
    if previous:  # same pod name, new container: only a kill or a crash does that
        return {"kind": "restarted" if previous.get("clean") else "crashed",
                "previous": {k: previous.get(k) for k in
                             ("version", "started_at", "last_seen", "memory_mb", "memory_limit_mb",
                              "hung_since")}}
    if other:
        kind = "upgraded" if other.get("version") != version else "redeployed"
        return {"kind": kind, "previous": {"version": other.get("version"), "pod": other.get("pod")}}
    return {"kind": "first_start"}


def _record(version, container, start, *, clean: bool) -> dict:
    used, limit = memory_mb()
    return {"version": version, "container": container, "pod": start["pod"], "start": start,
            "started_at": start["started_at"], "last_seen": _now(), "clean": clean,
            "memory_mb": used, "memory_limit_mb": limit, "hung_since": _hung_since()}


#: When the event loop stopped answering (epoch s), from a module that runs a loop
#: watchdog (templates set it): a "crashed" start after it was a liveness kill after a
#: hang, not an OOM kill.
blocked_since: Callable[[], Optional[float]] = lambda: None


def _hung_since() -> Optional[str]:
    since = blocked_since()
    return datetime.fromtimestamp(since, timezone.utc).isoformat(timespec="seconds") if since else None


def _keep_fresh(path: Path, version, container, start):
    """Heartbeat every BEAT_SECONDS (last_seen + memory: the OOM hint). Returns the
    clean_exit that writes clean=True; only an orderly shutdown calls it, so an OOM kill,
    a liveness kill that ends in SIGKILL, or a crash leaves clean=False."""
    stop = threading.Event()

    def beat():
        while not stop.wait(BEAT_SECONDS):
            try:
                _write(path, _record(version, container, start, clean=False))
            except OSError:
                pass

    def clean_exit():
        stop.set()
        try:
            _write(path, _record(version, container, start, clean=True))
        except OSError:
            pass

    threading.Thread(target=beat, name="health-beat", daemon=True).start()
    return clean_exit


def _log_start(service, version, start) -> None:
    from shared.log_events import log_event

    bad = start["kind"] in ("restarted", "crashed")
    log_event(f"module.{start['kind']}", outcome="failed" if bad else "success",
              level=logging.WARNING if bad else logging.INFO, target_type="module",
              target_id=service, version=version, pod=start["pod"], previous=start.get("previous"))


def _container_id() -> str:
    """Boot id + PID 1 start time: shared by every process of one container, new after a
    container restart. Without /proc (macOS) each process counts as its own container."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        started = Path("/proc/1/stat").read_text().rsplit(")", 1)[1].split()[19]
        return f"{boot}:{started}"
    except (OSError, IndexError):
        return f"pid:{os.getpid()}"


def memory_mb(root: Path = Path("/sys/fs/cgroup")) -> tuple[Optional[int], Optional[int]]:
    """(used, limit) of this container in MB, cgroup v2 then v1; None when unknown."""
    for used, limit in (("memory.current", "memory.max"),
                        ("memory/memory.usage_in_bytes", "memory/memory.limit_in_bytes")):
        try:
            u = int((root / used).read_text())
            raw = (root / limit).read_text().strip()
        except (OSError, ValueError):
            continue
        cap = None if raw == "max" or int(raw) >= 1 << 60 else int(raw) >> 20
        return u >> 20, cap
    return None, None


def _newest_other(folder: Path, own: Path, version: Optional[str]) -> dict:
    """The newest record of another pod, leaving out running replicas of our own version
    (a sibling of this rollout or a scale-out is not what we replaced)."""
    alive = (datetime.now(timezone.utc) - timedelta(seconds=2 * BEAT_SECONDS)).isoformat(timespec="seconds")
    records = [_read(p) for p in folder.glob("*.json") if p != own]
    return max((r for r in records if r and not (
        r.get("version") == version and not r.get("clean") and r.get("last_seen", "") > alive)),
        key=lambda r: r.get("last_seen", ""), default={})


def _prune(folder: Path) -> None:
    cutoff = time.time() - KEEP_SECONDS
    for p in folder.glob("*.json"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:  # another pod pruned it first
            pass


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write(path: Path, record: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record))
    os.replace(tmp, path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
