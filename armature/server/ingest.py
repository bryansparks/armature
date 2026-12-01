"""Run event ingest: verify, cap, redact, number, broadcast, then hand to the writer.

Events arrive on a mode 0600 Unix datagram socket or as NDJSON over HTTP. The
run and team always come from the event token, never from the event. Every
event is broadcast before it is stored (DESIGN.md, "Run history and live
activity"). A bad event is refused on its own and never stops the others.

Duplicates are dropped by ``eid`` (``<emitter nonce>:<counter>``), remembered
in memory per run. After a server restart that memory is empty, so a sender
that retries an event the old process had already stored can store it twice.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import socket
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, and_, func, insert, select, update

from armature.events import location
from armature.events.emitter import (
    MAX_ARTIFACT_BYTES,
    MAX_ARTIFACT_PARTS,
    artifact_problem,
)
from armature.events.redact import REDACTED, redact_text
from armature.events.summary import merge_summary, summary_patch
from armature.server import actions, runners, threads, trigger
from armature.server import secrets as secret_store
from armature.server.auth import valid_token
from armature.server.config import ActionConfig
from armature.server.crypto import Keyring
from armature.server.db import new_id
from armature.server.db.schema import (
    FINDING_DECISIONS,
    findings,
    run_events,
    runner_keys,
    runs,
    secrets,
    workflows,
)
from armature.server.live import LocalBroker, event_message, summary_message
from armature.server.tools import review
from armature.server.writer import EventWriter, StepChange, step_key, sweep_lost

log = logging.getLogger(__name__)

WIRE_VERSION = 1
MAX_EVENT_BYTES = 64 * 1024
MAX_DEPTH = 32
MAX_EVENTS_PER_RUN = 50_000
RATE_PER_S = 500.0
RATE_BURST = 2000.0
TOKEN_CACHE_S = 5.0
TOKEN_CACHE_MAX = 10_000
MISS_CACHE_MAX = 10_000
MAX_NONCES = 256
IP_POSTS_PER_S = 200.0
IP_POSTS_BURST = 400.0
SOCKET_RCVBUF = 4 * 1024 * 1024
SOCKET_QUEUE = 20_000
SUMMARY_INTERVAL_S = 1.0
SWEEP_INTERVAL_S = 60.0
IDLE_STATE_S = 600.0
TS_SKEW = timedelta(days=1)
MIN_SECRET = 4
KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
EID = re.compile(r"^([A-Za-z0-9_-]{1,64}):(\d{1,18})$")
SHA = re.compile(r"^[0-9a-f]{40}$")
MAX_RAISED_BY = 20
# Per step, as the engine caps them.
MAX_CANDIDATES = 50
MAX_BRANCH = 10_000
MAX_ATTEMPTS = 16
MAX_MODELS = 16
MODEL_USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
                      "cost_usd")
RUNNER_KEY = re.compile(r"\bark_[\w-]{40,}")
# Tool grants and vendor token shapes, should a step ever print one.
TOKEN_SHAPES = re.compile(r"\b(?:atg_[\w.-]{20,}|gh[opsur]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abeoprs]-[\w-]{10,}"
                          r"|xapp-[\w-]{10,}|lin_api_\w{20,})")
SURROGATE = re.compile("[\ud800-\udfff]")
# A finding's blocking flag when its payload gives none. Other decisions say nothing about it.
DECISION_BLOCKS = {"block": True, "suggest": False}
STRIPPED = ("run_id", "team_id", "token", "eid")
STEP_STATUS = {"step_start": "running", "step_end": "succeeded", "step_failed": "failed",
               "step_skipped": "skipped"}
SUCCEEDED = frozenset({"succeeded", "success", "ok", "completed", "complete", "done", "passed"})
CANCELED = frozenset({"canceled", "cancelled"})
RUN_KIND = func.coalesce(workflows.c.kind, "other")
# Only an instance runner key, which has no team, registers the host's own runs.
HOST_RUN = and_(runner_keys.c.id.is_not(None), runner_keys.c.team_id.is_(None))

TRUNCATED = "_truncated"
UPLOAD = re.compile(r"^[0-9a-f]{16}$")
MAX_UPLOADS = 4
# Per run, so a token holder cannot fill the database with distinctly named artifacts.
MAX_ARTIFACTS_PER_RUN = 50
MAX_ARTIFACT_BYTES_PER_RUN = 16 * 1024 * 1024

ACCEPTED, REJECTED, DUPLICATE = "accepted", "rejected", "duplicate"
# A run paused at a gate. Its job resumes it later on the same run.
WAITING = "waiting"


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def parse_ts(value: Any, now: datetime) -> datetime:
    """The sender's time when it is within a day of ``now``, else ``now``."""
    try:
        parsed = datetime.fromisoformat(value)
        parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        if now - TS_SKEW <= parsed <= now + TS_SKEW:
            return parsed.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        pass
    return now


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if math.isfinite(value) and value > 0 else 0.0


def _text(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def run_status(value: Any) -> str:
    text = str(value or "").lower()
    if text in SUCCEEDED:
        return "succeeded"
    if text in CANCELED:
        return "canceled"
    return "failed"


def shallow(value: Any, limit: int = MAX_DEPTH) -> bool:
    """True when ``value`` nests no deeper than ``limit``, checked without recursion."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth >= limit:
                return False
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return True


def _scrub(text: str, secret_values: tuple[str, ...]) -> str:
    return TOKEN_SHAPES.sub(REDACTED, RUNNER_KEY.sub(REDACTED, redact_text(text, secret_values)))


def redact(value: Any, secret_values: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _scrub(value, secret_values)
    if isinstance(value, dict):
        return {k: redact(v, secret_values) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secret_values) for v in value]
    return value


def _fix_surrogates(value: Any) -> Any:
    if isinstance(value, str):
        return SURROGATE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {_fix_surrogates(k): _fix_surrogates(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_fix_surrogates(v) for v in value]
    return value


def utf8(value: Any) -> Any:
    """``value`` with any lone surrogate replaced by U+FFFD, which no database or UTF-8 encoder takes."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except UnicodeEncodeError:
        return _fix_surrogates(value)


@dataclass
class Branches:
    expected: int = 0
    ended: set[str] = field(default_factory=set)
    failed: bool = False
    outputs: dict[str, Any] = field(default_factory=dict)


@dataclass
class Upload:
    """An artifact sent in parts, held until the last part arrives."""

    name: str
    media_type: str
    parts: int
    chunks: dict[int, str] = field(default_factory=dict)
    size: int = 0


def _index(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass
class RunState:
    run_id: str
    team_id: str
    project_id: str | None
    seq: int
    secrets: tuple[str, ...]
    summary: dict[str, Any]
    allowance: float = RATE_BURST
    refilled: float = field(default_factory=time.monotonic)
    rejected: int = 0
    seen: float = field(default_factory=time.monotonic)
    last_event_at: datetime | None = None
    published: float = 0.0
    summary_timer: asyncio.TimerHandle | None = None
    branches: dict[str, Branches] = field(default_factory=dict)
    eids: OrderedDict[str, int] = field(default_factory=OrderedDict)
    uploads: OrderedDict[str, Upload] = field(default_factory=OrderedDict)
    artifact_sizes: dict[str, int] = field(default_factory=dict)

    @property
    def ended(self) -> bool:
        return self.summary["status"] not in ("running", "queued", "lost")

    def allow(self) -> bool:
        now = time.monotonic()
        self.allowance = min(RATE_BURST, self.allowance + (now - self.refilled) * RATE_PER_S)
        self.refilled = now
        if self.allowance < 1:
            return False
        self.allowance -= 1
        return True

    def duplicate(self, eid: tuple[str, int] | None) -> bool:
        return eid is not None and eid[1] <= self.eids.get(eid[0], -1)

    def remember(self, eid: tuple[str, int] | None) -> None:
        if eid is None:
            return
        self.eids[eid[0]] = eid[1]
        self.eids.move_to_end(eid[0])
        while len(self.eids) > MAX_NONCES:
            self.eids.popitem(last=False)


def step_output(payload: dict[str, Any]) -> Any:
    """A step_end's output for run_steps, marked when the emitter cut it to fit an event."""
    output = payload.get("output")
    if not payload.get("truncated"):
        return output
    return {**output, TRUNCATED: True} if isinstance(output, dict) else {TRUNCATED: True, "value": output}


def parse_eid(value: Any) -> tuple[str, int] | None:
    match = EID.fullmatch(value) if isinstance(value, str) else None
    return (match.group(1), int(match.group(2))) if match else None


def about(subject: str | None, reported: Any) -> dict[str, Any]:
    """A run list row's subject, title, verdict, and links, the last three from the run's reported summary."""
    reported = reported if isinstance(reported, dict) else {}
    return {"subject": subject, "title": reported.get("title"), "verdict": reported.get("verdict"),
            "links": threads.links(subject, reported)}


def list_row(summary: dict[str, Any], configured: Sequence[ActionConfig] = ()) -> dict[str, Any]:
    """The fields a row of ``GET /api/runs`` has."""
    return {**{k: summary[k] for k in ("id", "team_id", "project_id", "workflow", "kind", "status", "triggered_by",
                                       "started_at", "finished_at", "cost_usd")},
            **about(summary.get("subject"), summary.get("summary")), "thread": summary.get("thread"),
            "outcome": summary.get("outcome"), "risk": summary.get("risk"), "trigger": summary.get("trigger"),
            "location": summary.get("location"), "host_cancel": actions.host_cancel(configured, summary)}


def run_columns() -> list:
    return [runs.c.id, runs.c.team_id, runs.c.project_id,
            func.coalesce(workflows.c.name, runs.c.workflow_name).label("workflow"), RUN_KIND.label("kind"),
            runs.c.status, func.coalesce(runs.c.triggered_by, runs.c.actor).label("triggered_by"), runs.c.trigger_kind,
            runs.c.started_at, runs.c.finished_at, runs.c.cost_usd, runs.c.input_tokens, runs.c.output_tokens,
            runs.c.rerun_of, runs.c.cancelled_by, runs.c.error, runs.c.subject, runs.c.thread, runs.c.summary,
            runs.c.outcome, runs.c.outcome_source, runs.c.risk, runs.c.risk_reasons, runs.c.head_sha,
            runs.c.location, runs.c.review_round, runs.c.prev_round_run_id, runs.c.review_kind,
            HOST_RUN.label("host_run")]


def run_query():
    return select(*run_columns()).select_from(
        runs.outerjoin(workflows, workflows.c.id == runs.c.workflow_id)
        .outerjoin(runner_keys, runner_keys.c.id == runs.c.runner_key_id))


def summary_of(row: Any) -> dict[str, Any]:
    summary = dict(row._mapping)
    summary["cost_usd"] = float(summary["cost_usd"]) if summary["cost_usd"] is not None else None
    summary["location"] = location.stored(summary["location"])
    return summary


def load_summary(conn: Connection, run_id: str) -> dict[str, Any] | None:
    row = conn.execute(run_query().where(runs.c.id == run_id)).first()
    return {**summary_of(row), "trigger": trigger.describe_one(conn, run_id)} if row else None


def team_secret_values(conn: Connection, keyring: Keyring, team_id: str) -> tuple[str, ...]:
    """Every secret value a run of this team could hold, for exact-value redaction. Raises if any won't open."""
    names = set(conn.execute(select(secrets.c.name).where(secrets.c.scope.in_([team_id, "*"]))).scalars())
    values = secret_store.resolve_for_run(conn, keyring, team_id, sorted(names)).values()
    return tuple(v for v in values if len(v) >= MIN_SECRET)


def _longest_first(values) -> tuple[str, ...]:
    return tuple(sorted(set(values), key=len, reverse=True))


class RateLimit:
    """A token bucket per key, the least recently seen keys forgotten first."""

    def __init__(self, per_s: float, burst: float, size: int = 10_000):
        self.per_s, self.burst, self.size = per_s, burst, size
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        allowance, last = self._buckets.get(key, (self.burst, now))
        allowance = min(self.burst, allowance + (now - last) * self.per_s)
        ok = allowance >= 1
        _remember(self._buckets, key, (allowance - 1 if ok else allowance, now), self.size)
        return ok


def finding_row(project_id: str | None, step_id: str | None, now: datetime, payload: dict[str, Any]) -> dict[str, Any]:
    """The findings row a ``finding`` event makes."""
    path = _text(payload.get("path"), 4096)
    body = _text(payload.get("body") or payload.get("message") or payload.get("claim"), 60_000)
    line = payload.get("line")
    line = line if isinstance(line, int) and not isinstance(line, bool) and 0 <= line < 2 ** 31 else None
    key = _text(payload.get("finding_key") or payload.get("id"), 64) or review.finding_key(
        {"path": path, "claim": payload.get("claim"), "body": body})
    disposition = _text(payload.get("disposition"), 32)
    decision = payload.get("decision")
    if decision not in FINDING_DECISIONS:
        decision = "drop" if disposition in ("drop_rebutted", "resolved") else None
    blocking = payload.get("blocking")
    raised_by = payload.get("raised_by") if isinstance(payload.get("raised_by"), list) else []
    raised_by = [r for r in (_text(r, 64) for r in raised_by[:MAX_RAISED_BY]) if r]
    fix_sha = payload.get("fix_sha")
    return {"project_id": project_id, "finding_key": key, "path": path, "line": line,
            "severity": _text(payload.get("severity"), 16), "disposition": disposition,
            "title": _text(payload.get("title"), 2000), "body": body, "step_id": step_id, "created_at": now,
            "raised_by": raised_by or None, "decision": decision, "reason": _text(payload.get("reason"), 2000),
            "fix_sha": fix_sha if isinstance(fix_sha, str) and SHA.fullmatch(fix_sha) else None,
            "blocking": blocking if isinstance(blocking, bool) else DECISION_BLOCKS.get(decision)}


def candidate_row(team_id: str, project_id: str | None, key: str, step_id: str, now: datetime,
                  payload: dict[str, Any]) -> dict[str, Any] | None:
    """The finding_candidates row a ``candidate`` event makes, or None when its ordinal is out of range."""
    ordinal = _index(payload.get("ordinal"))
    if ordinal is None or not 0 <= ordinal < MAX_CANDIDATES:
        return None
    path, claim = _nul_free(payload.get("path"), 4096), _nul_free(payload.get("claim"), 2000)
    body = _nul_free(payload.get("body"), 60_000)
    line = _index(payload.get("line"))
    blocking = payload.get("blocking")
    return {"team_id": team_id, "project_id": project_id, "step_key": key,
            "specialist": _nul_free(payload.get("specialist"), 64) or step_id[:64], "ordinal": ordinal,
            "finding_key": review.finding_key({"path": path, "claim": claim, "body": body}), "path": path,
            "line": line if line is not None and 0 <= line < 2 ** 31 else None,
            "severity": _nul_free(payload.get("severity"), 16),
            "blocking": blocking if isinstance(blocking, bool) else None, "claim": claim, "body": body,
            "suggestion": _nul_free(payload.get("suggestion"), 60_000), "created_at": now}


def _nul_free(value: Any, limit: int) -> str | None:
    """Text for an llm_calls column, without the NUL characters Postgres rejects."""
    return _text(value.replace("\x00", ""), limit) if isinstance(value, str) else None


def _attempt(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {"tier": _nul_free(value.get("tier"), 64), "model": _nul_free(value.get("model"), 191),
            "input_tokens": int(_number(value.get("input_tokens"))),
            "output_tokens": int(_number(value.get("output_tokens"))),
            "cost_usd": _number(value.get("cost_usd")), "outcome": _nul_free(value.get("outcome"), 32)}


def _model_usage(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    found = {}
    for model, usage in list(value.items())[:MAX_MODELS]:
        name = _nul_free(model, 191)
        if name and isinstance(usage, dict):
            found[name] = {k: _number(v) if k == "cost_usd" else int(_number(v)) for k, v in usage.items()
                           if k in MODEL_USAGE_FIELDS}
    return found or None


def llm_call_row(team_id: str, seq: int, key: str | None, now: datetime, payload: dict[str, Any], cost: float,
                 tokens_in: int, tokens_out: int) -> dict[str, Any]:
    """The llm_calls row a ``cost`` event makes: what model, tier, and effort actually produced the step's output."""
    attempts = payload.get("attempts")
    attempts = [a for a in map(_attempt, attempts[:MAX_ATTEMPTS]) if a] if isinstance(attempts, list) else []
    index = _index(payload.get("escalation_index"))
    return {"team_id": team_id, "seq": seq, "step_key": _nul_free(key, 191),
            "model_id": _nul_free(payload.get("model"), 191), "provider": _nul_free(payload.get("provider"), 64),
            "alias": _nul_free(payload.get("alias"), 191), "tier": _nul_free(payload.get("tier"), 64),
            "requested_effort": _nul_free(payload.get("requested_effort"), 16),
            "reported_effort": _nul_free(payload.get("effort"), 16),
            "escalation_index": index if index is not None and 0 <= index < MAX_ATTEMPTS else None,
            "input_tokens": tokens_in, "output_tokens": tokens_out, "cost_usd": cost, "attempts": attempts or None,
            "model_usage": _model_usage(payload.get("model_usage")), "cached": payload.get("cached") is True,
            "created_at": now}


def store_findings(engine: Engine, keyring: Keyring, run_id: str, step_id: str, payloads: list[dict[str, Any]],
                   now: datetime) -> None:
    """The findings rows of ``payloads``, redacted as ingest redacts, for a run no live hub holds."""
    # Imported here, since the matcher's module imports this one.
    from armature.server.insights import candidates

    with engine.begin() as conn:
        row = conn.execute(select(runs.c.team_id, runs.c.project_id).where(runs.c.id == run_id)).first()
        if row is None or not payloads:
            return
        hidden = _longest_first(team_secret_values(conn, keyring, row.team_id))
        conn.execute(insert(findings), [{"id": new_id(), "run_id": run_id,
                                         **finding_row(row.project_id, step_id, now, utf8(redact(p, hidden)))}
                                        for p in payloads])
        candidates.rematch(conn, run_id)


# The run fields only server code writes, which a live run's in-memory summary takes from the row.
SERVER_FIELDS = ("outcome", "outcome_source", "risk", "risk_reasons", "head_sha", "review_round", "prev_round_run_id",
                 "review_kind")


class LiveHub:
    """Owns the broker, the writer, the socket, and the in-memory state of runs in progress."""

    def __init__(self, engine: Engine, keyring: Keyring, clock: Callable[[], datetime], *,
                 socket_path: str = "", lost_after: timedelta = timedelta(minutes=30),
                 sse_per_user: int = 8, sse_total: int = 500, actions: Sequence[ActionConfig] = ()):
        self.engine = engine
        self.actions = actions
        self.keyring = keyring
        self.clock = clock
        self.socket_path = str(Path(socket_path).expanduser()) if socket_path else ""
        self.lost_after = lost_after
        self.sse_per_user = sse_per_user
        self.sse_total = sse_total
        self.broker = LocalBroker()
        self.writer = EventWriter(engine, clock)
        self.ip_limit = RateLimit(IP_POSTS_PER_S, IP_POSTS_BURST)
        self.running = False
        self.closing = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runs: dict[str, RunState] = {}
        self._loading: dict[str, asyncio.Future] = {}
        self._tokens: OrderedDict[str, tuple[runners.RunToken, float]] = OrderedDict()
        self._misses: OrderedDict[str, float] = OrderedDict()
        self._sock: socket.socket | None = None
        self._datagrams: asyncio.Queue[bytes] | None = None
        self._tasks: list[asyncio.Task] = []
        self._streams: dict[str, int] = {}
        self.accepted = 0
        self.rejected = 0
        self.duplicates = 0
        self.errors = 0
        self.socket_dropped = 0
        self.lag_ms: list[float] = []

    @property
    def unix_endpoint(self) -> str | None:
        return self.socket_path if self._sock is not None else None

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.writer.start()
        if self.socket_path:
            self._open_socket()
        self._tasks.append(asyncio.create_task(self._sweeper(), name="armature-lost-sweep"))
        self._tasks.append(asyncio.create_task(self._lag_monitor(), name="armature-lag"))
        self.running = True

    async def stop(self) -> None:
        self.running = False
        self.closing = True
        try:
            if self._sock is not None:
                self._loop.remove_reader(self._sock.fileno())
                while self._datagrams is not None and not self._datagrams.empty():
                    await self.ingest(self._datagrams.get_nowait())
            for task in self._tasks:
                task.cancel()
            for task in self._tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self._tasks.clear()
            for state in self._runs.values():
                if state.summary_timer is not None:
                    state.summary_timer.cancel()
        finally:
            await self.writer.stop()
            if self._sock is not None:
                self._sock.close()
                self._sock = None
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.socket_path)

    # The socket.

    def _open_socket(self) -> None:
        path = Path(self.socket_path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise RuntimeError(f"{path} exists and is not a socket")
        temp = path.parent / f".{path.name}.{os.getpid()}.tmp"
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_RCVBUF)
        except OSError:
            log.warning("could not raise SO_RCVBUF on %s to %d", path, SOCKET_RCVBUF)
        # Created 0600 under the umask and renamed into place, so no other user can ever send to it.
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(temp))
        finally:
            os.umask(old_umask)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        sock.setblocking(False)
        self._sock = sock
        self._datagrams = asyncio.Queue(SOCKET_QUEUE)
        self._loop.add_reader(sock.fileno(), self._on_readable)
        self._tasks.append(asyncio.create_task(self._drain_socket(), name="armature-socket"))

    def _on_readable(self) -> None:
        for _ in range(512):
            try:
                data = self._sock.recv(MAX_EVENT_BYTES + 1)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                log.exception("event socket read failed")
                return
            try:
                self._datagrams.put_nowait(data)
            except asyncio.QueueFull:
                self.socket_dropped += 1

    async def _drain_socket(self) -> None:
        handled = 0
        while True:
            data = await self._datagrams.get()
            try:
                await self.ingest(data)
            except Exception:
                log.exception("event from the socket failed")
            handled += 1
            if handled % 200 == 0:
                await asyncio.sleep(0)

    # Ingest.

    async def ingest(self, raw: bytes, header_token: str | None = None) -> str:
        """One event. Returns ACCEPTED, REJECTED, or DUPLICATE, and never raises."""
        try:
            outcome = await self._ingest(raw, header_token)
        except Exception:
            self.errors += 1
            log.warning("refused an event that failed to process", exc_info=True)
            outcome = REJECTED
        if outcome == ACCEPTED:
            self.accepted += 1
        elif outcome == DUPLICATE:
            self.duplicates += 1
        else:
            self.rejected += 1
        return outcome

    async def _ingest(self, raw: bytes, header_token: str | None) -> str:
        if len(raw) > MAX_EVENT_BYTES:
            return REJECTED
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return REJECTED
        if not isinstance(event, dict) or event.get("v") != WIRE_VERSION:
            return REJECTED
        token = event.get("token") or header_token
        if not isinstance(token, str) or not valid_token(token):
            return REJECTED
        run = await self._token(runners.digest(self.keyring, token))
        if run is None or run.expires_at <= self.clock():
            return REJECTED
        state = self._runs.get(run.run_id) or await self._state(run, token)
        if state is None or state.ended:
            return REJECTED
        kind, step_id, payload = event.get("kind"), event.get("step_id"), event.get("payload")
        if not isinstance(kind, str) or not KIND.fullmatch(kind):
            return REJECTED
        if step_id is not None and (not isinstance(step_id, str) or not step_id or len(step_id) > 191):
            return REJECTED
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or not shallow(payload):
            return REJECTED
        eid = parse_eid(event.get("eid"))
        if state.duplicate(eid):
            return DUPLICATE
        # Any step holds the run token, so only a run_suspend the engine signed skips the run's limits.
        ends = kind == "run_end" or (kind == "run_suspend"
                                     and runners.signed_suspend(self.keyring, state.run_id, payload))
        if not ends and (state.seq >= MAX_EVENTS_PER_RUN or not state.allow()):
            state.rejected += 1
            return REJECTED
        now = self.clock()
        ts = parse_ts(event.get("ts"), now)
        if kind == "artifact":
            return self._artifact(state, eid, step_id, ts, now, payload)
        payload = utf8(redact({k: v for k, v in payload.items() if k not in STRIPPED}, state.secrets))
        if step_id is not None:
            step_id = utf8(_scrub(step_id, state.secrets))[:191]
        state.remember(eid)
        if state.rejected:
            self._accept(state, "dropped", None, now, now, {"count": state.rejected, "reason": "server_limit"})
            state.rejected = 0
        self._accept(state, kind, step_id, ts, now, payload)
        return ACCEPTED

    def _artifact(self, state: RunState, eid: tuple[str, int] | None, step_id: str | None, ts: datetime,
                  now: datetime, payload: dict[str, Any]) -> str:
        """One part of an artifact. The whole artifact is redacted and stored when its last part arrives."""
        name, media_type, content = payload.get("name"), payload.get("media_type"), payload.get("content")
        part, parts = _index(payload.get("part", 0)), _index(payload.get("parts", 1))
        if (artifact_problem(name, media_type, content) or parts is None or part is None
                or not 1 <= parts <= MAX_ARTIFACT_PARTS or not 0 <= part < parts):
            return REJECTED
        state.remember(eid)
        if parts > 1:
            upload_id = payload.get("upload")
            if not isinstance(upload_id, str) or not UPLOAD.fullmatch(upload_id):
                return REJECTED
            upload = state.uploads.get(upload_id)
            if upload is None:
                upload = state.uploads[upload_id] = Upload(name=name, media_type=media_type, parts=parts)
                while len(state.uploads) > MAX_UPLOADS:
                    state.uploads.popitem(last=False)
            elif (upload.name, upload.media_type, upload.parts) != (name, media_type, parts):
                return REJECTED
            previous = upload.chunks.get(part)
            upload.size += len(content.encode("utf-8", "surrogatepass")) - (
                len(previous.encode("utf-8", "surrogatepass")) if previous is not None else 0)
            upload.chunks[part] = content
            if upload.size > MAX_ARTIFACT_BYTES:
                del state.uploads[upload_id]
                return REJECTED
            if len(upload.chunks) < parts:
                return ACCEPTED
            del state.uploads[upload_id]
            content = "".join(upload.chunks[index] for index in range(parts))
        content = utf8(_scrub(content, state.secrets))
        if step_id is not None:
            step_id = utf8(_scrub(step_id, state.secrets))[:191]
        size = len(content.encode("utf-8"))
        sizes = state.artifact_sizes
        if name not in sizes and len(sizes) >= MAX_ARTIFACTS_PER_RUN:
            return REJECTED
        if sum(sizes.values()) - sizes.get(name, 0) + size > MAX_ARTIFACT_BYTES_PER_RUN:
            return REJECTED
        sizes[name] = size
        self._accept(state, "artifact", step_id, ts, now, {"name": name, "media_type": media_type, "size": size})
        self.writer.add_artifact(state.run_id, {"name": name, "step_id": step_id, "media_type": media_type,
                                                "content": content, "size": size, "created_at": now})
        return ACCEPTED

    async def _token(self, token_digest: str) -> runners.RunToken | None:
        now = time.monotonic()
        hit = self._tokens.get(token_digest)
        if hit is not None and now - hit[1] < TOKEN_CACHE_S:
            self._tokens.move_to_end(token_digest)
            return hit[0]
        missed = self._misses.get(token_digest)
        if missed is not None and now - missed < TOKEN_CACHE_S:
            return None
        try:
            found = await asyncio.to_thread(self._read, lambda conn: runners.lookup_token(conn, token_digest))
        except Exception:
            log.exception("event token lookup failed")
            return None
        if found is None:
            _remember(self._misses, token_digest, now, MISS_CACHE_MAX)
            self._tokens.pop(token_digest, None)
        else:
            _remember(self._tokens, token_digest, (found, now), TOKEN_CACHE_MAX)
            self._misses.pop(token_digest, None)
        return found

    def forget_tokens(self) -> None:
        """Drop cached token lookups, so a revocation takes effect now rather than in TOKEN_CACHE_S."""
        self._tokens.clear()
        self._misses.clear()

    async def _state(self, run: runners.RunToken, token: str) -> RunState | None:
        pending = self._loading.get(run.run_id)
        if pending is None:
            pending = self._loading[run.run_id] = asyncio.ensure_future(self._load_state(run, token))
            pending.add_done_callback(lambda _: self._loading.pop(run.run_id, None))
        return await asyncio.shield(pending)

    async def _load_state(self, run: runners.RunToken, token: str) -> RunState | None:
        def load(conn: Connection):
            summary = load_summary(conn, run.run_id)
            if summary is None or summary["team_id"] != run.team_id:
                return None
            seq = conn.execute(select(func.max(run_events.c.seq)).where(run_events.c.run_id == run.run_id)).scalar()
            return summary, seq or 0, team_secret_values(conn, self.keyring, run.team_id)

        try:
            loaded = await asyncio.to_thread(self._read, load)
        except Exception:
            # Storing events we could not redact is worse than refusing them.
            log.exception("could not load run %s for ingest, refusing its events", run.run_id)
            return None
        if loaded is None:
            return None
        if run.run_id in self._runs:
            return self._runs[run.run_id]
        summary, seq, secret_values = loaded
        state = RunState(run_id=run.run_id, team_id=run.team_id, project_id=summary["project_id"],
                         seq=max(seq, self.writer.max_seq(run.run_id)),
                         secrets=_longest_first((*secret_values, token)), summary=summary)
        self._runs[run.run_id] = state
        return state

    def _read(self, fn: Callable[[Connection], Any]) -> Any:
        with self.engine.begin() as conn:
            return fn(conn)

    def _accept(self, state: RunState, kind: str, step_id: str | None, ts: datetime, now: datetime,
                payload: dict[str, Any]) -> None:
        event = {"seq": state.seq + 1, "ts": _iso(ts), "kind": kind, "step_id": step_id, "payload": payload}
        message = event_message(state.run_id, state.team_id, state.project_id, event)
        state.seq += 1
        state.seen = time.monotonic()
        state.last_event_at = now
        self.broker.publish(message)
        change = self.writer.add_event(state.run_id, {**event, "ts": ts})
        change.last_event_at = now
        summary = state.summary
        changed = immediate = False
        if summary["status"] == "lost":
            summary.update(status="running", finished_at=None)
            changed = immediate = True
        parent = _text(payload.get("parent_step"), 191)
        if kind in STEP_STATUS and step_id is not None:
            key = step_key(step_id, parent)
            step = change.steps.setdefault(key, StepChange(step_id=step_id))
            self._step(state, step, key, kind, ts, parent, payload)
        elif kind == "cost":
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            cost = _number(payload.get("cost_usd", payload.get("total_cost_usd")))
            tokens_in = int(_number(payload.get("input_tokens", usage.get("input_tokens"))))
            tokens_out = int(_number(payload.get("output_tokens", usage.get("output_tokens"))))
            change.cost_usd += cost
            change.input_tokens += tokens_in
            change.output_tokens += tokens_out
            key = step_key(step_id, parent) if step_id is not None else None
            change.llm_calls.append(llm_call_row(state.team_id, event["seq"], key, now, payload, cost, tokens_in,
                                                 tokens_out))
            if key is not None:
                step = change.steps.setdefault(key, StepChange(step_id=step_id))
                step.cost_usd += cost
                step.input_tokens += tokens_in
                step.output_tokens += tokens_out
                step.parent_step = parent or step.parent_step
            summary["cost_usd"] = (summary["cost_usd"] or 0.0) + cost
            summary["input_tokens"] = (summary["input_tokens"] or 0) + tokens_in
            summary["output_tokens"] = (summary["output_tokens"] or 0) + tokens_out
            changed = changed or bool(cost or tokens_in or tokens_out)
        elif kind == "finding":
            key = step_key(step_id, parent) if step_id is not None else None
            change.findings.append(finding_row(state.project_id, key, now, payload))
        elif kind == "candidate" and step_id is not None:
            branch = _index(payload.get("branch"))
            # A fan-out branch's findings are kept apart from its siblings', which reuse the same ordinals.
            key = step_key(step_id if branch is None or not 0 <= branch < MAX_BRANCH else f"{step_id}#{branch}",
                           parent)
            row = candidate_row(state.team_id, state.project_id, key, step_id, now, payload)
            if row is not None:
                change.candidates.append(row)
        elif kind == "summary":
            patch = summary_patch(payload)
            if summary.get("outcome_source") == "server":
                patch.pop("outcome", None)
            if patch:
                change.summary = merge_summary(change.summary, patch)
                summary["summary"] = merge_summary(summary.get("summary"), patch)
                if "outcome" in patch:
                    summary["outcome"] = patch["outcome"]
                self._join_thread(state)
                changed = immediate = True
        elif kind == "run_end":
            status = run_status(payload.get("status"))
            error = None if status == "succeeded" else _text(payload.get("error") or payload.get("reason"), 10_000)
            change.end = (status, now, error)
            summary.update(status=status, finished_at=now, error=error)
            changed = immediate = True
        elif kind == "run_suspend" and runners.signed_suspend(self.keyring, state.run_id, payload):
            # Live only. The run's row turns waiting when its gate opens, so a pause with no gate never sticks.
            summary.update(status=WAITING, finished_at=None, error=None)
            changed = immediate = True
        if self._locate(summary, change, kind, payload):
            changed = immediate = True
        if changed:
            self._publish_summary(state, immediate)

    @staticmethod
    def _locate(summary: dict[str, Any], change: Any, kind: str, payload: dict[str, Any]) -> bool:
        """Record where the run executed: a summary's stated location, or a higher-ranked one an event reveals."""
        found = location.parse(payload.get("location")) if kind == "summary" else None
        if found is None:
            found = location.from_event(kind, payload)
            if not location.better(summary.get("location"), found):
                return False
        if found == summary.get("location"):
            return False
        change.location = summary["location"] = found
        return True

    def _step(self, state: RunState, step: StepChange, key: str, kind: str, ts: datetime, parent: str | None,
              payload: dict[str, Any]) -> None:
        step.parent_step = parent or step.parent_step
        if kind == "step_start":
            step.status = "running"
            step.started_at = step.started_at or ts
            count = payload.get("branches")
            count = len(count) if isinstance(count, list) else count
            if isinstance(count, int) and not isinstance(count, bool) and count > 1:
                # A fan-out narrower than its items starts the step more than once. Keep the first tracker.
                state.branches.setdefault(key, Branches(expected=count))
            return
        failed = kind == "step_failed" and not payload.get("fail_as_value")
        if kind == "step_failed":
            step.error = _text(payload.get("reason") or payload.get("error"), 10_000) or step.error
        tracked = state.branches.get(key)
        branch = payload.get("branch")
        if tracked is not None and branch is not None:
            tracked.ended.add(str(branch))
            tracked.failed = tracked.failed or failed
            if "output" in payload:
                tracked.outputs[str(branch)] = step_output(payload)
            if len(tracked.ended) < tracked.expected:
                return
            del state.branches[key]
            step.status, step.finished_at = ("failed" if tracked.failed else "succeeded"), ts
            step.output = [tracked.outputs.get(str(index)) for index in range(tracked.expected)]
            step.has_output = True
            return
        step.status = STEP_STATUS[kind]
        step.finished_at = ts
        if "output" in payload:
            step.output, step.has_output = step_output(payload), True

    # Run summaries.

    def _join_thread(self, state: RunState) -> None:
        """Mirror what the writer's thread update does to this run and the team's other live runs."""
        thread, joined = threads.joining(state.summary.get("subject"), state.summary["summary"])
        if thread is None:
            return
        state.summary["thread"] = state.summary.get("thread") or thread
        for other in self._runs.values():
            if (other is not state and other.team_id == state.team_id and other.summary.get("thread") is None
                    and other.summary.get("subject") in joined):
                other.summary["thread"] = thread
                self._publish_summary(other, True)

    def run_started(self, summary: dict[str, Any]) -> None:
        # A run resumed from a gate starts again under a new token, so its paused state is forgotten.
        self._runs.pop(summary["id"], None)
        if self.running:
            self.broker.publish(summary_message(summary, list_row(summary, self.actions)))

    def _publish_summary(self, state: RunState, immediate: bool) -> None:
        wait = state.published + SUMMARY_INTERVAL_S - time.monotonic()
        if not immediate and wait > 0:
            if state.summary_timer is None:
                state.summary_timer = self._loop.call_later(wait, self._publish_now, state)
            return
        self._publish_now(state)

    def _publish_now(self, state: RunState) -> None:
        if state.summary_timer is not None:
            state.summary_timer.cancel()
            state.summary_timer = None
        state.published = time.monotonic()
        self.broker.publish(summary_message(dict(state.summary), list_row(state.summary, self.actions)))

    def run_changed(self, run_id: str) -> None:
        """Publish the risk and outcome server code just wrote for a run. Safe to call from any thread."""
        if not self.running or self._loop is None:
            return
        with self.engine.connect() as conn:
            stored = load_summary(conn, run_id)
        if stored is not None:
            self._loop.call_soon_threadsafe(self._server_wrote, stored)

    def server_findings(self, run_id: str, step_id: str, payloads: list[dict[str, Any]],
                        parent: str | None = None) -> None:
        """Record findings server code decided as the run's own ``finding`` events. Safe to call from any thread.

        A run the hub holds takes them as if its runner sent them, so open pages see them. Any other run gets the
        findings rows only. ``parent`` is the step that called the workflow ``step_id`` is in.
        """
        if self.running and self._loop is not None and run_id in self._runs:
            self._loop.call_soon_threadsafe(self._server_findings, run_id, step_id, payloads, parent)
            return
        store_findings(self.engine, self.keyring, run_id, step_key(step_id, parent), payloads, self.clock())

    def _server_findings(self, run_id: str, step_id: str, payloads: list[dict[str, Any]],
                         parent: str | None = None) -> None:
        state = self._runs.get(run_id)
        now = self.clock()
        if state is None:
            # The run left the hub after the call was handed over, so its rows are written off the loop instead.
            self._loop.run_in_executor(None, store_findings, self.engine, self.keyring, run_id,
                                       step_key(step_id, parent), payloads, now)
            return
        for payload in payloads:
            self._accept(state, "finding", step_id, now, now,
                         utf8(redact({**payload, "parent_step": parent} if parent else payload, state.secrets)))

    def _server_wrote(self, stored: dict[str, Any]) -> None:
        state = self._runs.get(stored["id"])
        if state is None:
            self.broker.publish(summary_message(stored, list_row(stored, self.actions)))
            return
        state.summary.update({k: stored[k] for k in SERVER_FIELDS})
        self._publish_now(state)

    def summary(self, run_id: str) -> dict[str, Any] | None:
        state = self._runs.get(run_id)
        return dict(state.summary) if state is not None else None

    # Reads that see events the writer has not stored yet.

    async def events_after(self, run_id: str, after: int, limit: int) -> list[dict[str, Any]]:
        """Up to ``limit`` events with seq above ``after``, oldest first."""
        return await self._events(run_id, after, None, limit)

    async def events_before(self, run_id: str, before: int, limit: int) -> list[dict[str, Any]]:
        """The ``limit`` events just below ``before``, oldest first."""
        return await self._events(run_id, 0, before, limit)

    async def _events(self, run_id: str, after: int, before: int | None, limit: int) -> list[dict[str, Any]]:
        def read(conn: Connection) -> list[dict[str, Any]]:
            query = (select(run_events.c.seq, run_events.c.ts, run_events.c.kind, run_events.c.step_id,
                            run_events.c.payload).where(run_events.c.run_id == run_id, run_events.c.seq > after))
            if before is None:
                query = query.order_by(run_events.c.seq)
            else:
                query = query.where(run_events.c.seq < before).order_by(run_events.c.seq.desc())
            return [{"seq": r.seq, "ts": _iso(r.ts), "kind": r.kind, "step_id": r.step_id, "payload": r.payload}
                    for r in conn.execute(query.limit(limit)).all()]

        pending = [{"seq": e["seq"], "ts": _iso(e["ts"]), "kind": e["kind"], "step_id": e["step_id"],
                    "payload": e["payload"]} for e in self.writer.pending(run_id, after)
                   if before is None or e["seq"] < before]
        stored = await asyncio.to_thread(self._read, read)
        merged = {e["seq"]: e for e in (*stored, *pending)}
        seqs = sorted(merged)
        return [merged[seq] for seq in (seqs[:limit] if before is None else seqs[-limit:])]

    async def last_seq(self, run_id: str) -> int:
        state = self._runs.get(run_id)
        if state is not None:
            return state.seq

        def read(conn: Connection) -> int:
            return conn.execute(select(func.max(run_events.c.seq)).where(run_events.c.run_id == run_id)).scalar() or 0

        return max(await asyncio.to_thread(self._read, read), self.writer.max_seq(run_id))

    # Stream slots.

    def open_stream(self, user_id: str) -> bool:
        if sum(self._streams.values()) >= self.sse_total or self._streams.get(user_id, 0) >= self.sse_per_user:
            return False
        self._streams[user_id] = self._streams.get(user_id, 0) + 1
        return True

    def close_stream(self, user_id: str) -> None:
        left = self._streams.get(user_id, 0) - 1
        if left > 0:
            self._streams[user_id] = left
        else:
            self._streams.pop(user_id, None)

    # Housekeeping.

    async def sweep(self) -> list[str]:
        """Mark runs silent for ``lost_after`` as lost, and forget idle run state."""
        await self.writer.flush()
        now = self.clock()
        cutoff = now - self.lost_after
        lost = await self.writer.run_in_writer(lambda conn: sweep_lost(conn, now, self.lost_after))
        for run_id in lost:
            state = self._runs.get(run_id)
            if state is not None and state.last_event_at is not None and state.last_event_at >= cutoff:
                # It spoke after the flush above. The next flush marks it running again.
                continue
            summary = await asyncio.to_thread(self._read, lambda conn, r=run_id: load_summary(conn, r))
            if summary is None:
                continue
            if state is None:
                self.broker.publish(summary_message(summary, list_row(summary, self.actions)))
            elif state.summary["status"] == "running":
                state.summary.update(status=summary["status"], finished_at=summary["finished_at"])
                self._publish_now(state)
        idle = time.monotonic() - IDLE_STATE_S
        for run_id, state in list(self._runs.items()):
            if (state.seen < idle and state.summary_timer is None and not state.branches
                    and not self.writer.max_seq(run_id)):
                del self._runs[run_id]
        return lost

    async def end_run(self, run_id: str, status: str, error: str | None = None) -> bool:
        """End a run the server stopped itself, such as by a cancel action. Returns whether it changed."""
        await self.writer.flush()
        now = self.clock()

        def end(conn: Connection) -> bool:
            changed = conn.execute(update(runs).where(runs.c.id == run_id, runs.c.status.in_(("running", "lost")))
                                   .values(status=status, finished_at=now, error=error)).rowcount == 1
            if changed:
                runners.revoke_tokens(conn, [run_id])
            return changed

        if not await self.writer.run_in_writer(end):
            return False
        summary = await asyncio.to_thread(self._read, lambda conn: load_summary(conn, run_id))
        if summary is None:
            return True
        state = self._runs.get(run_id)
        if state is None:
            self.broker.publish(summary_message(summary, list_row(summary, self.actions)))
        else:
            state.summary.update(status=summary["status"], finished_at=summary["finished_at"], error=error)
            self._publish_now(state)
        return True

    async def _sweeper(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_INTERVAL_S)
            try:
                await self.sweep()
            except Exception:
                log.exception("lost-run sweep failed")

    async def _lag_monitor(self) -> None:
        interval = 0.1
        while True:
            started = time.perf_counter()
            await asyncio.sleep(interval)
            self.lag_ms.append(max(0.0, (time.perf_counter() - started - interval) * 1000))
            del self.lag_ms[:-6000]

    def stats(self) -> dict[str, Any]:
        return {"accepted": self.accepted, "rejected": self.rejected, "duplicates": self.duplicates,
                "errors": self.errors, "socket_dropped": self.socket_dropped, "overflows": self.broker.overflows,
                "subscribers": self.broker.subscribers, "flushes": self.writer.flushes, "rows": self.writer.rows,
                "flush_failures": self.writer.failures, "writer_dropped": self.writer.dropped,
                "writer_dropped_changes": self.writer.dropped_changes, "backlog": self.writer.backlog}


def _remember(cache: OrderedDict, key: str, value: Any, limit: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)
