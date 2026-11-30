"""One background worker for every poster and thumbnail the dashboard draws.

**Why** (2026-11-29). A house whose server runs in WSL reads its media
folders from a Windows drive through drvfs; on a DRAM-less QLC SSD, heavy
random reads freeze the whole PC. The first visit to the Videos page asked
for ~50 posters at once (the grid's lazy-loading margin), each an ffprobe
plus up to two ffmpeg opens, two at a time, while the walk ran one thread
per library. ``nice``/``ionice`` can't help: the reads happen on the
Windows side of drvfs, outside Linux's I/O scheduler. So the pacing lives
here, in the app.

**The rules**, for ``/api/videos/poster`` and ``/api/images/thumb`` alike:

* **Never block a request.** A picture that isn't made yet is queued and the
  route answers ``204`` with ``Cache-Control: no-store``; the tile shows a
  neutral placeholder. When the picture is saved the state socket says so
  (``media_thumbs.ready``, naming the library, the path as asked and the
  size bucket), and a tile still waiting for it asks again.
* **One job at a time, the newest request first.** The page on screen asked
  last, so its tiles go before a page scrolled past. Asking again for a
  queued picture moves it to the front. At most :data:`MAX_PENDING` wait;
  past that the oldest requests are dropped (a tile still on screen asks
  again when the page is revisited).
* **Paced.** A :data:`GAP_SEC` rest between files, and a read budget of
  :data:`READ_BUDGET_BYTES_PER_MIN` (an estimate per job: a poster's seek
  reads a header and a keyframe, a thumbnail reads the whole picture).
* **Quiet during a voice turn.** Before each job the worker asks the core
  whether a turn is being answered (``GET /v1/voice/activity``, the
  document jobs' check) and waits while one is.
* **Failures.** A ``.none`` mark is written only for a definite failure
  (ffmpeg exited non-zero at both seeks or found no frame; Pillow refused
  the picture). A timeout, a missing program or an I/O error retries later
  with a growing back-off (:data:`RETRY_BASE_SEC` doubling to
  :data:`RETRY_MAX_SEC`), never marked. The marks written before this rule
  (a lost race wrote one, under a week-long cache header) are cleared once
  on upgrade (:func:`clear_failed_marks_once`).
* **Caching.** A saved picture is served with its cache key as a strong
  ``ETag`` and ``304`` for a matching ``If-None-Match``; when the URL
  carries that key (``&v=``) the answer is ``private, max-age=31536000,
  immutable`` (private: a device token can ride in the URL). Without it,
  ``private, no-cache`` (revalidate, then 304).

Process-local; the queue is plain Python under a thread lock, and the
consumer task starts on the first job in whatever event loop asked.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional

from fastapi.responses import FileResponse, Response

log = logging.getLogger(__name__)

Outcome = Literal["ok", "failed", "retry"]

#: Rest between two files.
GAP_SEC = 0.25
#: The read budget, bytes a minute, and how much of it may be spent at once.
READ_BUDGET_BYTES_PER_MIN = 120 * 1024 * 1024
READ_BURST_BYTES = 24 * 1024 * 1024
#: Estimated bytes one poster job reads (container header + one keyframe).
POSTER_READ_EST = 2 * 1024 * 1024
#: A thumbnail is charged its file size, at most this.
THUMB_READ_CAP = 64 * 1024 * 1024
#: Jobs waiting at most; the oldest requests go past this.
MAX_PENDING = 2000
#: Back-off after a job that may succeed later (timeout, I/O error).
RETRY_BASE_SEC = 30.0
RETRY_MAX_SEC = 3600.0
#: How often a voice turn is asked about while one runs, and the longest a
#: job waits for one (a turn left open by a bug never stops the queue).
VOICE_POLL_SEC = 1.0
VOICE_MAX_WAIT_SEC = 300.0
#: The poster/thumbnail paths the route resolved the slow way, remembered
#: this long so a page reloaded in a hurry doesn't stat every file again.
KNOWN_TTL_SEC = 120.0
#: The library registry, rebuilt at most this often for these routes.
REGISTRY_TTL_SEC = 10.0

IMMUTABLE = "private, max-age=31536000, immutable"
REVALIDATE = "private, no-cache"
NOT_READY = "no-store"
#: A picture that definitely can't be made; its URL changes with the file.
FAILED = "private, max-age=86400"

#: The one-time clear of the old ``.none`` marks leaves this in each folder.
CLEARED_MARK = ".none-marks-cleared-v1"

#: Orphaned posters: looked for at most this often, and only files older
#: than the grace are deleted (a drive that is away for a while keeps its
#: posters that long).
GC_EVERY_SEC = 24 * 3600.0
GC_GRACE_SEC = 14 * 86400.0
GC_MARK = ".last-orphan-sweep"


# ─── The read budget ─────────────────────────────────────────────────────────
class ReadBudget:
    """``per_minute`` bytes a minute, at most ``burst`` saved up. One
    consumer, so no lock: :meth:`charge` says how long to wait."""

    def __init__(self, per_minute: float = READ_BUDGET_BYTES_PER_MIN,
                 burst: float = READ_BURST_BYTES, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.rate = float(per_minute) / 60.0
        self.burst = float(burst)
        self._clock = clock
        self._tokens = self.burst
        self._t = clock()
        self.charged = 0

    def charge(self, n: int) -> float:
        """Pay for ``n`` bytes now; the seconds to wait before reading them."""
        now = self._clock()
        self._tokens = min(self.burst, self._tokens + (now - self._t) * self.rate)
        self._t = now
        self._tokens -= max(0, n)
        self.charged += max(0, n)
        return max(0.0, -self._tokens / self.rate)


# ─── Jobs and the worker ─────────────────────────────────────────────────────
@dataclass
class Job:
    key: str                                   # unique per picture: "poster:<k>"
    run: Callable[[], Awaitable[Outcome]]
    est_bytes: int = POSTER_READ_EST
    sentinel: Optional[Path] = None            # written on a definite failure
    idents: list[dict[str, Any]] = field(default_factory=list)   # what `ready` names
    seq: int = 0


async def _default_voice_busy() -> bool:
    from domovoi.config import settings as core_settings

    if core_settings.use_stubs:
        return False
    from web.backend.api.chat_doc_jobs import voice_busy

    return await voice_busy()


class ThumbWorker:
    """The queue and its one consumer (see the module docstring)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, Job] = {}
        self._seq = 0
        self._retry: dict[str, tuple[int, float]] = {}
        self._task: Optional[asyncio.Task[None]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.budget = ReadBudget()
        self.gap_sec = GAP_SEC
        self.autostart = True
        self.on_ready: Optional[Callable[[str, dict[str, Any]], Awaitable[None]]] = None
        self.voice_busy: Callable[[], Awaitable[bool]] = _default_voice_busy
        self.sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self.clock: Callable[[], float] = time.monotonic
        self.stats: dict[str, int] = {}
        self.reset_stats()

    def reset_stats(self) -> None:
        self.stats = {"queued": 0, "done": 0, "failed": 0, "retried": 0,
                      "running": 0, "max_running": 0, "voice_waits": 0, "dropped": 0}

    def reset(self) -> None:
        """Forget everything (tests)."""
        with self._lock:
            self._pending.clear()
            self._retry.clear()
            self._task = None
            self._loop = None
        self.budget = ReadBudget()
        self.reset_stats()

    def pending_keys(self) -> list[str]:
        """Queued keys, the next to run first."""
        with self._lock:
            return [j.key for j in sorted(self._pending.values(), key=lambda j: -j.seq)]

    def enqueue(self, job: Job) -> bool:
        """Queue ``job`` (or move a queued one with its key to the front).
        False when its key is backing off after a retry."""
        with self._lock:
            back = self._retry.get(job.key)
            if back is not None and self.clock() < back[1]:
                return False
            self._seq += 1
            cur = self._pending.get(job.key)
            if cur is not None:
                cur.seq = self._seq
                for ident in job.idents:
                    if ident not in cur.idents and len(cur.idents) < 4:
                        cur.idents.append(ident)
            else:
                job.seq = self._seq
                self._pending[job.key] = job
                self.stats["queued"] += 1
                while len(self._pending) > MAX_PENDING:
                    oldest = min(self._pending.values(), key=lambda j: j.seq)
                    del self._pending[oldest.key]
                    self.stats["dropped"] += 1
            start = self.autostart
        if start:
            self._ensure_task()
        return True

    def _ensure_task(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        with self._lock:
            alive = (self._task is not None and not self._task.done() and self._loop is loop)
            if alive:
                return
            self._loop = loop
            self._task = loop.create_task(self._run(), name="media-thumbs")

    def _pop(self, *, ending_task: bool = False) -> Optional[Job]:
        with self._lock:
            if not self._pending:
                if ending_task:
                    self._task = None
                return None
            job = max(self._pending.values(), key=lambda j: j.seq)
            del self._pending[job.key]
            return job

    async def _run(self) -> None:
        while True:
            job = self._pop(ending_task=True)
            if job is None:
                return
            await self._do(job)
            await self.sleep(self.gap_sec)

    async def drain(self) -> int:
        """Run every queued job here and now, in priority order (tests, the
        harness). Returns how many ran."""
        n = 0
        while (job := self._pop()) is not None:
            await self._do(job)
            n += 1
            if self._pending:
                await self.sleep(self.gap_sec)
        return n

    async def _busy(self) -> bool:
        try:
            return bool(await self.voice_busy())
        except Exception:  # noqa: BLE001 — a failed check never stops the queue
            return False

    async def _do(self, job: Job) -> None:
        waited = 0.0
        counted = False
        while waited < VOICE_MAX_WAIT_SEC and await self._busy():
            if not counted:
                self.stats["voice_waits"] += 1
                counted = True
            await self.sleep(VOICE_POLL_SEC)
            waited += VOICE_POLL_SEC
        wait = self.budget.charge(job.est_bytes)
        if wait > 0:
            await self.sleep(wait)
        self.stats["running"] += 1
        self.stats["max_running"] = max(self.stats["max_running"], self.stats["running"])
        try:
            outcome: Outcome = await job.run()
        except Exception as e:  # noqa: BLE001 — a job's bug retries, never kills the queue
            log.warning("media thumbs: %s failed unexpectedly: %s", job.key, e)
            outcome = "retry"
        finally:
            self.stats["running"] -= 1
        if outcome == "ok":
            with self._lock:
                self._retry.pop(job.key, None)
            self.stats["done"] += 1
            await self._announce(job)
        elif outcome == "failed":
            with self._lock:
                self._retry.pop(job.key, None)
            self.stats["failed"] += 1
            if job.sentinel is not None:
                try:
                    job.sentinel.parent.mkdir(parents=True, exist_ok=True)
                    job.sentinel.touch()
                except OSError as e:
                    log.debug("media thumbs: could not mark %s: %s", job.key, e)
        else:
            with self._lock:
                attempts = self._retry.get(job.key, (0, 0.0))[0] + 1
                delay = min(RETRY_MAX_SEC, RETRY_BASE_SEC * (2 ** (attempts - 1)))
                self._retry[job.key] = (attempts, self.clock() + delay)
            self.stats["retried"] += 1

    async def _announce(self, job: Job) -> None:
        cb = self.on_ready
        if cb is None or not job.idents:
            return
        try:
            await cb("media_thumbs.ready", {"data": {"items": list(job.idents)}})
        except Exception as e:  # noqa: BLE001 — a dead socket never stops the queue
            log.debug("media thumbs: ready event failed: %s", e)


WORKER = ThumbWorker()


# ─── Answers ─────────────────────────────────────────────────────────────────
def etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """RFC 9110 If-None-Match: weak comparison against any listed tag."""
    if not if_none_match:
        return False
    for tag in if_none_match.split(","):
        tag = tag.strip()
        if tag == "*" or (tag[2:] if tag.startswith("W/") else tag) == etag:
            return True
    return False


def answer(
    *,
    key: str,
    kind: str,
    out: Path,
    sentinel: Path,
    media_type: str,
    request_v: Optional[str],
    if_none_match: Optional[str],
    make: Callable[[], Awaitable[Outcome]],
    ident: dict[str, Any],
    est_bytes: int,
) -> Response:
    """The poster/thumbnail answer for cache key ``key``: 304, the saved
    picture, 204 for a definite failure, or queue it and 204 no-store.
    Touches only the cache folder (local disk), never the library."""
    etag = f'"{key}"'
    cache = IMMUTABLE if request_v == key else REVALIDATE
    headers = {"ETag": etag, "Cache-Control": cache}
    if etag_matches(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    if out.is_file():
        return FileResponse(out, media_type=media_type, headers=headers)
    if sentinel.is_file():
        return Response(status_code=204, headers={"Cache-Control": FAILED})
    WORKER.enqueue(Job(key=f"{kind}:{key}", run=make, est_bytes=est_bytes,
                       sentinel=sentinel, idents=[ident]))
    return Response(status_code=204, headers={"Cache-Control": NOT_READY})


# ─── Small caches for the slow path ──────────────────────────────────────────
class KnownKeys:
    """``(route, library, path as asked, size) → (source file, cache key,
    bytes)`` for :data:`KNOWN_TTL_SEC`: a page reloaded in a hurry doesn't
    resolve and stat every file over drvfs again."""

    def __init__(self, ttl: float = KNOWN_TTL_SEC, max_items: int = 20000) -> None:
        self.ttl = ttl
        self.max_items = max_items
        self._lock = threading.Lock()
        self._items: dict[tuple[Any, ...], tuple[float, Path, str, int]] = {}

    def get(self, k: tuple[Any, ...]) -> Optional[tuple[Path, str, int]]:
        with self._lock:
            got = self._items.get(k)
            if got is None:
                return None
            if time.monotonic() - got[0] > self.ttl:
                del self._items[k]
                return None
            return got[1], got[2], got[3]

    def put(self, k: tuple[Any, ...], src: Path, key: str, size: int) -> None:
        with self._lock:
            if len(self._items) >= self.max_items:
                self._items.clear()
            self._items[k] = (time.monotonic(), src, key, size)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


KNOWN = KnownKeys()

_registry: dict[str, Any] = {"at": float("-inf"), "libs": None}


async def libraries(build: Callable[[], Awaitable[list[Any]]]) -> dict[str, Any]:
    """``{id: MediaLibrary}`` from ``build``; the real registry builder's
    answer is reused for :data:`REGISTRY_TTL_SEC` (it reads the plugin rows
    and scans the drives). Any other builder (a test's) is called as is."""
    from web.backend.api import files_security

    if build is not files_security.build_libraries:
        return {lib.id: lib for lib in await build()}
    now = time.monotonic()
    libs = _registry["libs"]
    if libs is not None and now - _registry["at"] < REGISTRY_TTL_SEC:
        return libs
    libs = {lib.id: lib for lib in await build()}
    _registry.update(at=time.monotonic(), libs=libs)
    return libs


def forget_registry() -> None:
    _registry.update(at=float("-inf"), libs=None)


# ─── Upkeep ──────────────────────────────────────────────────────────────────
def clear_failed_marks_once(dirs: list[Path]) -> int:
    """Delete every ``.none`` mark under each of ``dirs`` once, then leave
    :data:`CLEARED_MARK` there so it never runs again. Before 2026-11-29 a
    poster that lost a race (a timeout) was marked failed for good, under
    a week-long cache header; this lets those try again. Returns how many
    marks went."""
    gone = 0
    for d in dirs:
        mark = d / CLEARED_MARK
        try:
            if mark.exists():
                continue
            if d.is_dir():
                for p in d.rglob("*.none"):
                    try:
                        p.unlink()
                        gone += 1
                    except OSError:
                        pass
            d.mkdir(parents=True, exist_ok=True)
            mark.touch()
        except OSError as e:
            log.warning("media thumbs: could not clear old failure marks in %s: %s", d, e)
    if gone:
        log.info("media thumbs: cleared %d old failure marks (one time)", gone)
    return gone


def collect_orphans(cache_dir: Path, live: set[str], *, now: Optional[float] = None) -> int:
    """Delete posters (and marks) whose key no current file has: their
    video was deleted, moved or changed. Only after a complete walk of
    every library (the caller's job), at most once per
    :data:`GC_EVERY_SEC`, and only files older than :data:`GC_GRACE_SEC`.
    Local disk only. Returns how many files went."""
    now = time.time() if now is None else now
    mark = cache_dir / GC_MARK
    try:
        if mark.exists() and now - mark.stat().st_mtime < GC_EVERY_SEC:
            return 0
        entries = list(os.scandir(cache_dir))
    except OSError:
        return 0
    gone = 0
    for e in entries:
        name = e.name
        if name.startswith(".") or not (name.endswith(".jpg") or name.endswith(".none")):
            continue
        key = name.split(".", 1)[0]
        if key in live:
            continue
        try:
            if now - e.stat().st_mtime < GC_GRACE_SEC:
                continue
            os.unlink(e.path)
            gone += 1
        except OSError:
            continue
    try:
        mark.touch()
        os.utime(mark, (now, now))
    except OSError:
        pass
    if gone:
        log.info("media thumbs: removed %d posters whose video is gone", gone)
    return gone


async def boot() -> None:
    """At web start: the one-time clear of the old failure marks."""
    from domovoi.config import settings as core_settings

    dirs = [Path(core_settings.video_posters_dir).expanduser(),
            Path(core_settings.image_thumbs_dir).expanduser()]
    await asyncio.to_thread(clear_failed_marks_once, dirs)


__all__ = [
    "FAILED", "IMMUTABLE", "Job", "KNOWN", "NOT_READY", "REVALIDATE", "ReadBudget",
    "ThumbWorker", "WORKER", "answer", "boot", "clear_failed_marks_once", "collect_orphans",
    "etag_matches", "libraries",
]
