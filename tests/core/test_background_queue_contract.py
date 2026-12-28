"""Frozen C-08/C-09 behavior, observed against real disposable SQLite storage.

Stage guards are deliberately inside tests: an absent future source boundary is
an assertion failure, never a collection failure or a simulated implementation.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.util
import inspect
import json
import math
import random
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from statistics import quantiles

import pytest

from core.test_swarm_binding_reliability import canonical_sqlite_lifecycle, payload, world
from fixtures.swarm import (
    CausalGate, ExpectedEffect, ManualClock, ObservedEffect, SwarmRunMetadata,
    reconcile_exact_effects,
)

pytestmark = [pytest.mark.core, pytest.mark.regression,
              pytest.mark.usefixtures("test_agent")]
SEED = 20260927
SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
EPOCH = datetime(2026, 9, 27, tzinfo=timezone.utc)

# D3 is the registered pair vocabulary, not an implementation-derived oracle.
EVENT_PAIRS = {
    "admission": ("accepted", "duplicate", "digest_conflict", "busy", "shutting_down"),
    "retry_after": ("busy",),
    "queue_items": ("accepted", "ready", "leased", "retry_wait"),
    "queue_bytes": ("accepted", "ready", "leased", "retry_wait"),
    "high_water": ("items", "bytes", "concurrency"),
    "oldest_eligible": ("observed",), "queue_wait": ("claimed",),
    "run_time": ("succeeded", "retry_wait", "failed_terminal", "cancelled", "stale_fence"),
    "worker_claim": ("claimed",), "attempt": ("started",), "retry": ("scheduled",),
    "dead_letter": ("failed_terminal",),
    "cancellation": ("requested", "cancelled", "commit_started"), "lease": ("expired",),
    "fence": ("stale_fence",), "active_workers": ("observed",),
    "project_service": ("started",), "starvation": ("window_ge_5s",),
    "shutdown": ("admitted", "drained", "checkpointed", "cancelled_retryable",
                 "remaining_recoverable", "workers_stopped", "deadline_exceeded"),
    "recovery": ("recovered",),
    "lifecycle": ("starting", "running", "draining", "stopped", "degraded"),
}


def event_numbers(kind):
    return (None if kind == "lifecycle" else 3 if kind in {
        "admission", "oldest_eligible", "queue_wait", "run_time"} else None,
        None if kind in {"lifecycle", "oldest_eligible"} else 1)


def assert_queue_events(events):
    for event in events:
        assert event.kind in EVENT_PAIRS
        assert event.outcome in EVENT_PAIRS[event.kind]
        assert event.observed_at.tzinfo is not None
        assert event.observed_at.utcoffset() == timedelta(0)
        for value in (event.value, event.duration_ms):
            assert value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 0)
        if event.kind == "lifecycle":
            assert event.value is event.duration_ms is event.lane is event.canonical_project_key_hash is None


def required(module, *names):
    assert importlib.util.find_spec(module) is not None, f"Frozen contract absent: {module}"
    loaded = importlib.import_module(module)
    missing = [name for name in names if not hasattr(loaded, name)]
    assert not missing, f"Frozen contract absent: {module}: {', '.join(missing)}"
    assert loaded.__file__ is not None and Path(loaded.__file__).resolve().is_relative_to(SOURCE_ROOT), (
        f"Wrong artifact under test: {loaded.__file__}")
    return loaded


def scheduler_contract():
    module = required("scribe_mcp.background.scheduler", "BackgroundSchedulerConfigV1",
                      "BackgroundSchedulerMetricsV1", "BackgroundSchedulerV1")
    assert "project_weights" in inspect.signature(module.BackgroundSchedulerConfigV1).parameters, (
        "Frozen D1 contract absent: BackgroundSchedulerConfigV1.project_weights")
    return module


def worker_contract():
    return required("scribe_mcp.background.worker", "BackgroundWorkerV1",
                    "BackgroundCancellationProbeV1", "BackgroundExecutionOutcomeV1",
                    "BackgroundWorkerStepV1", "SeededRetryPolicyV1")


def service_contract():
    return required("scribe_mcp.background.service", "BackgroundJobServiceV1",
                    "BackgroundServiceConfigV1", "BackgroundServiceHealthV1",
                    "BackgroundShutdownReceiptV1", "BackgroundQueueEventV1",
                    "BackgroundDigestConflictError", "BackgroundQueueBusyError",
                    "BackgroundServiceShuttingDownError", "BackgroundOperationNotFoundError")


def lifecycle_contract():
    return required("scribe_mcp.server", "get_background_job_service",
                    "get_background_job_service_health", "_startup", "_shutdown",
                    "schedule_background_task", "drain_background_tasks")


def now(clock):
    return EPOCH + timedelta(seconds=clock.now())


async def canonical_projects(backend, root, labels):
    """Persist real project identities; duplicate display names are deliberate."""
    result = {}
    for label in labels:
        repo = root / label
        repo.mkdir(parents=True, exist_ok=True)
        record = await backend.upsert_project(name="shared-label", repo_root=str(repo),
            progress_log_path=str(repo / "PROGRESS_LOG.md"))
        result[label] = record.project_key
    assert len(set(result.values())) == len(result)
    return result


def limits(*, items=128, size=1048576, project_items=64, project_size=524288):
    models = required("scribe_mcp.background.models", "BackgroundQueueLimitsV1")
    return models.BackgroundQueueLimitsV1(items, size, project_items, project_size, 25)


def intent(clock, project, ordinal, *, lane="heavy", size=64):
    models = required("scribe_mcp.background.models", "BackgroundOperationIntentV1")
    operation = f"{project}:{lane}:{ordinal}"
    return models.BackgroundOperationIntentV1(operation, project, lane, operation,
        hashlib.sha256(operation.encode()).hexdigest(), size, "durable", now(clock))


async def ready(store, row, bound):
    model = required("scribe_mcp.background.models", "BackgroundTransitionOutcomeV1")
    admitted = await store.admit(row, bound)
    assert admitted.status == "accepted"
    receipt = admitted.receipt
    return await store.transition(receipt.operation_id, receipt.state_version,
        receipt.fencing_token, model.BackgroundTransitionOutcomeV1("ready"))


async def finish(store, receipt, state="succeeded"):
    model = required("scribe_mcp.background.models", "BackgroundTransitionOutcomeV1")
    outcome = model.BackgroundTransitionOutcomeV1(state,
        result_ref=f"effect:{receipt.operation_id}" if state == "succeeded" else None)
    return await store.transition(receipt.operation_id, receipt.state_version,
                                  receipt.fencing_token, outcome)


@asynccontextmanager
async def queue_world(tmp_path, *, stage="scheduler", bound=None, concurrency=4):
    scheduler = scheduler_contract()
    if stage in {"worker", "service"}:
        worker_contract()
    if stage == "service":
        service_contract()
    clock = ManualClock()
    async with canonical_sqlite_lifecycle(tmp_path / "queue.db") as backend:
        store_type = required("scribe_mcp.background.store", "BackgroundReceiptStoreV1")
        store = store_type.BackgroundReceiptStoreV1(backend, clock=lambda: now(clock))
        config = scheduler.BackgroundSchedulerConfigV1(concurrency, 1, 1, 1)
        scheduling = scheduler.BackgroundSchedulerV1(store, config, clock=lambda: now(clock))
        yield clock, backend, store, scheduling, bound or limits()


def retry_policy():
    return worker_contract().SeededRetryPolicyV1(3, 100, 400, 17, SEED)


def make_worker(name, scheduling, store, handler, clock):
    return worker_contract().BackgroundWorkerV1(name, scheduling, store, handler,
        retry_policy(), lease_ms=1000, clock=lambda: now(clock))


def make_service(store, handler, clock, events, *, bound=None, workers=2):
    service = service_contract()
    config = service.BackgroundServiceConfigV1(bound or limits(),
        scheduler_contract().BackgroundSchedulerConfigV1(4, 1, 1, 1), workers,
        1000, retry_policy(), 100)
    return service.BackgroundJobServiceV1(store, handler, config,
        clock=lambda: now(clock), emit=events.append)


def reconcile_receipt_effects(receipts, effects, *, capacity=(), fairness=()):
    """Feed actual sink writes and durable receipt identities into the one C-14 oracle."""
    expected, observed = [], []
    for row in receipts:
        wanted = ExpectedEffect("queue", row.operation_id, "caller", "app", "session",
            row.canonical_project_key, None, row.canonical_project_key,
            row.payload_digest, "background", "OK")
        expected.append(wanted)
    by_id = {row.operation_id: row for row in expected}
    for operation, project, digest in effects:
        row = by_id[operation]
        observed.append(ObservedEffect(**(asdict(row) | {
            "target_project_key": project, "mutation_fingerprint": digest}),
            default_after=row.default_project_key))
    metadata = SwarmRunMetadata("source-tree", SEED, {}, {"caller": 1},
        background_queue={"capacity_samples": tuple(capacity),
                          "fairness_samples": tuple(fairness)})
    result = reconcile_exact_effects(expected, observed, metadata=metadata)
    assert result.verdict == "PASS", result.as_json_dict()
    return result


async def task_result(task):
    return await asyncio.wait_for(task, 3)


async def clean_tasks(tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class EmittedEvents(list):
    """Wait for real sink observations without sleeps or predicted events."""
    def __init__(self):
        super().__init__()
        self.changed = asyncio.Event()

    def append(self, event):
        super().append(event)
        self.changed.set()

    def select(self, kind, outcome):
        return [event for event in self if (event.kind, event.outcome) == (kind, outcome)]

    async def wait(self, kind, outcome, count=1):
        async def observed():
            while len(self.select(kind, outcome)) < count:
                self.changed.clear()
                if len(self.select(kind, outcome)) < count:
                    await self.changed.wait()
            return self.select(kind, outcome)
        return await asyncio.wait_for(observed(), 3)


def assert_emission(events, kind, outcome, values, *, durations=None):
    actual = [event for event in events if (event.kind, event.outcome) == (kind, outcome)]
    assert [event.value for event in actual] == values, (kind, outcome, actual)
    assert [event.duration_ms for event in actual] == (durations if durations is not None else [None] * len(values))
    assert_queue_events(actual)
    return actual


class QueueDouble:
    """In-memory recover/claim facade; the turn oracle reads these same rows."""

    def __init__(self, clock):
        self.clock, self.rows, self.admitted = clock, {}, 0
        self.fault, self.refused = None, set()

    def add(self, lane, project, *, units=1, created_at=None):
        self.admitted += 1
        key = f"{self.admitted:06d}"
        self.rows[key] = SimpleNamespace(operation_id=key, lane=lane, canonical_project_key=project,
            state="ready", payload_bytes=units * 65536, created_at=created_at or now(self.clock),
            updated_at=now(self.clock), next_attempt_at=None, lease_expires_at=None)

    def live(self, at):
        return [row for row in self.rows.values() if row.state == "leased" and row.lease_expires_at > at]

    def claimable(self, at):
        return [row for row in self.rows.values() if row.state == "ready"
                or (row.state == "retry_wait" and row.next_attempt_at <= at)
                or (row.state == "leased" and row.lease_expires_at <= at)]

    async def recover(self, at):
        return SimpleNamespace(
            receipts=tuple(SimpleNamespace(**vars(row)) for row in self.rows.values()),
            reclaimable_operation_ids=tuple(row.operation_id for row in self.rows.values()
                if row.state == "leased" and row.lease_expires_at <= at),
            pending_items=len(self.rows),
            pending_bytes=sum(row.payload_bytes for row in self.rows.values()))

    async def claim(self, partition, worker_id, lease_ms):
        at = now(self.clock)
        key = (partition.lane, partition.canonical_project_key)
        action = self.fault(key) if self.fault else None
        if action == "raise":
            raise RuntimeError("claim")
        if action == "nothing":
            self.refused.add(key)
            return None
        rows = sorted((row for row in self.claimable(at)
                       if (row.lane, row.canonical_project_key) == key),
                      key=lambda row: (row.created_at, row.operation_id))
        if not rows:
            return None
        row = rows[0]
        row.state, row.lease_expires_at = "leased", at + timedelta(milliseconds=lease_ms)
        row.updated_at = at
        return SimpleNamespace(**vars(row))


def legal_partitions(double, config, at, refused=()):
    """Partitions that may take a slot now, derived from store truth only."""
    live = double.live(at)
    busy = Counter(row.canonical_project_key for row in live)
    lanes = Counter(row.lane for row in live)
    waiting = {(row.lane, row.canonical_project_key) for row in double.claimable(at)
               if busy[row.canonical_project_key] < config.max_project_concurrency} - set(refused)
    if len(live) >= config.global_concurrency:
        return set()
    shared = config.global_concurrency - config.control_reserved_slots
    durable_waiting = any(lane == "durable" for lane, _ in waiting)
    free_after = config.global_concurrency - len(live) - 1
    unfilled = config.durable_reserved_slots - lanes["durable"]
    legal = set()
    for lane, project in waiting:
        # Only durable work itself may use what its waiting work has reserved.
        if lane != "durable" and durable_waiting and free_after < unfilled:
            continue
        if lane == "control":
            pass
        elif lanes["durable"] + lanes["heavy"] >= shared:
            continue
        elif lane == "heavy" and lanes["heavy"] >= max(0, shared - config.durable_reserved_slots):
            continue
        legal.add((lane, project))
    return legal


class TestSBRScheduler:
    def test_required_contract_is_present(self):
        scheduler = scheduler_contract()
        assert {"store", "config", "clock"} <= set(inspect.signature(
            scheduler.BackgroundSchedulerV1).parameters)
        assert all(callable(getattr(scheduler.BackgroundSchedulerV1, name, None))
                   for name in ("recover", "claim_next", "metrics_snapshot"))

    @pytest.mark.asyncio
    async def test_equal_project_progress_with_control_reserve(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            projects = await canonical_projects(backend, tmp_path / "identities", ("A", "B", "C", "control", "extra-0", "extra-1", "extra-2"))
            for project in (projects["A"], projects["B"], projects["C"]):
                for ordinal in range(12):
                    await ready(store, intent(clock, project, ordinal), bound)
            starts = Counter({projects[label]: 0 for label in ("A", "B", "C")})
            fairness, capacity = [], []
            eligible_since = {project: now(clock) for project in starts}
            measured_waits = []
            for round_number in range(12):
                for turn in range(3):
                    row = await scheduling.claim_next(f"worker-{turn}", lease_ms=1000)
                    assert row is not None
                    age = int((now(clock) - eligible_since[row.canonical_project_key]).total_seconds() * 1000)
                    measured_waits.append(age)
                    assert age < 5000
                    eligible_since[row.canonical_project_key] = now(clock)
                    starts[row.canonical_project_key] += 1
                    assert max(starts.values()) - min(starts.values()) <= 1
                    snapshot = await store.recover(now(clock))
                    leased = [r for r in snapshot.receipts if r.state == "leased"]
                    sample = {"items": snapshot.pending_items, "items_limit": 128,
                        "bytes": snapshot.pending_bytes, "bytes_limit": 1048576,
                        "global": len(leased), "global_limit": 4, "project": max(Counter(
                            r.canonical_project_key for r in leased).values()), "project_limit": 1,
                        "heavy": sum(r.lane == "heavy" for r in leased), "heavy_limit": 2}
                    capacity.append(sample)
                    await finish(store, row)
                    clock.advance(1000)
                assert set(starts.values()) == {round_number + 1}
                fairness.append(dict(lead_units=max(starts.values()) - min(starts.values()),
                    eligible_peer_share=max(starts.values()) / sum(starts.values()),
                    starvation_ms=max(measured_waits[-3:])))
            assert starts == {projects[label]: 12 for label in ("A", "B", "C")}
            control = await ready(store, intent(clock, projects["control"], 0, lane="control"), bound)
            heavy = [await ready(store, intent(clock, projects[f"extra-{i}"], 0), bound) for i in range(3)]
            claims = [await scheduling.claim_next(f"reserve-{i}", lease_ms=1000) for i in range(4)]
            claims = [r for r in claims if r is not None]
            assert control.operation_id in {r.operation_id for r in claims}
            assert next(i for i, row in enumerate(claims) if row.operation_id == control.operation_id) < 3
            assert sum(r.lane == "heavy" for r in claims) <= 2
            assert len({r.canonical_project_key for r in claims}) == len(claims)
            assert len(heavy) == 3
            reconcile_receipt_effects([], [], capacity=capacity, fairness=fairness)
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 0

    @pytest.mark.asyncio
    async def test_project_weight_2_1_1_is_within_one_quantum(self, tmp_path):
        async with queue_world(tmp_path, concurrency=8) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            projects = await canonical_projects(backend, tmp_path / "identities", ("A", "B", "C"))
            config = module.BackgroundSchedulerConfigV1(4, 1, 1, 1,
                control_quantum=1, durable_quantum=1, heavy_quantum=1,
                project_weights=((projects["A"], 2), (projects["B"], 1), (projects["C"], 1)))
            scheduling = module.BackgroundSchedulerV1(store, config, clock=lambda: now(clock))
            admitted, effects, counts = [], [], Counter()
            weights = dict(config.project_weights)
            eligible_since = {project: now(clock) for project in weights}
            for project in weights:
                for n in range(12):
                    admitted.append(await ready(store, intent(clock, project, n, lane="heavy"), bound))
            for turn in range(12):
                row = await scheduling.claim_next("weighted", lease_ms=1000)
                assert row is not None
                assert row.lane == "heavy"
                measured_age = int((now(clock) - eligible_since[row.canonical_project_key]).total_seconds() * 1000)
                assert measured_age < 5000
                eligible_since[row.canonical_project_key] = now(clock)
                counts[row.canonical_project_key] += 1
                done = await finish(store, row)
                effects.append((done.operation_id, done.canonical_project_key, done.payload_digest))
                clock.advance(750)
                for project, weight in weights.items():
                    assert abs(counts[project] - (turn + 1) * weight / 4) <= weight
                if (turn + 1) % 4 == 0:
                    rounds = (turn + 1) // 4
                    assert counts == {projects["A"]: 2 * rounds,
                                      projects["B"]: rounds, projects["C"]: rounds}
                    assert max(counts.values()) / sum(counts.values()) == 0.5
            for _ in range(24):
                row = await scheduling.claim_next("weighted", lease_ms=1000)
                assert row is not None
                done = await finish(store, row)
                effects.append((done.operation_id, done.canonical_project_key, done.payload_digest))
            assert await scheduling.claim_next("empty", lease_ms=1000) is None
            assert (await store.recover(now(clock))).pending_items == 0
            assert len(effects) == len({row[0] for row in effects}) == 36
            reconcile_receipt_effects(admitted, effects)
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 0

    @pytest.mark.asyncio
    async def test_configured_idle_project_has_no_turn_capacity_or_banked_credit(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            keys = await canonical_projects(backend, tmp_path / "identities", ("idle", "B", "C"))
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 1, 1, 1,
                    project_weights=((keys["idle"], 2), (keys["B"], 1), (keys["C"], 1))),
                clock=lambda: now(clock))
            for label in ("B", "C"):
                for n in range(40):
                    await ready(store, intent(clock, keys[label], n), bound)
            counts = Counter()
            for _ in range(48):
                row = await scheduling.claim_next("idle-observer", lease_ms=1000)
                assert row is not None and row.canonical_project_key != keys["idle"]
                snapshot = await store.recover(now(clock))
                assert [value.operation_id for value in snapshot.receipts if value.state == "leased"] == [row.operation_id]
                counts[row.canonical_project_key] += 1
                await finish(store, row)
                clock.advance(100)
                assert abs(counts[keys["B"]] - counts[keys["C"]]) <= 1
                assert keys["idle"] not in dict(scheduling.metrics_snapshot().project_service_starts)
            assert (await store.recover(now(clock))).pending_items == 32
            for n in range(12):
                await ready(store, intent(clock, keys["idle"], n), bound)
            fresh = Counter()
            for turn in range(12):
                row = await scheduling.claim_next("newly-eligible", lease_ms=1000)
                assert row is not None
                fresh[row.canonical_project_key] += 1
                await finish(store, row)
                # Every prefix stays within one configured quantum; accumulated
                # idle credit cannot purchase an arbitrarily long initial burst.
                for label, weight in (("idle", 2), ("B", 1), ("C", 1)):
                    assert abs(fresh[keys[label]] - (turn + 1) * weight / 4) <= weight
                assert (await store.recover(now(clock))).pending_items == 44 - turn - 1

    @pytest.mark.parametrize("weights", [(("A", 0),), (("A", -1),), (("A", True),),
        (("", 1),), ((" ", 1),), (("A", 1), ("A", 2))])
    def test_project_weight_config_rejects_invalid_keys_and_weights(self, weights):
        module = scheduler_contract()
        with pytest.raises(ValueError):
            module.BackgroundSchedulerConfigV1(4, 1, 1, 1, project_weights=weights)

    def test_project_weight_config_normalizes_canonical_pairs(self):
        module = scheduler_contract()
        config = module.BackgroundSchedulerConfigV1(4, 1, 1, 1,
            project_weights=(("C", 1), ("A", 2), ("B", 1)))
        assert config.project_weights == (("A", 2), ("B", 1), ("C", 1))

    @pytest.mark.asyncio
    async def test_lane_quantum_is_independent_of_project_weights(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            keys = await canonical_projects(backend, tmp_path / "identities", ("control", "durable", "heavy"))
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 1, 1, 1, control_quantum=2,
                    durable_quantum=1, heavy_quantum=1, project_weights=()), clock=lambda: now(clock))
            for lane, key in keys.items():
                for n in range(24):
                    await ready(store, intent(clock, key, n, lane=lane), bound)
            counts = Counter()
            for turn in range(16):
                row = await scheduling.claim_next("lane-worker", lease_ms=1000)
                assert row is not None
                counts[row.lane] += 1
                await finish(store, row)
                if (turn + 1) % 4 == 0:
                    rounds = (turn + 1) // 4
                    assert counts == {"control": 2 * rounds, "durable": rounds, "heavy": rounds}

    @pytest.mark.asyncio
    async def test_project_cap_holds_with_multiple_same_project_candidates(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            keys = await canonical_projects(backend, tmp_path / "identities", ("A", "B"))
            for n in range(3):
                await ready(store, intent(clock, keys["A"], n), bound)
            await ready(store, intent(clock, keys["B"], 0, lane="control"), bound)
            claimed = [await scheduling.claim_next(f"cap-worker-{n}", lease_ms=1000) for n in range(4)]
            claimed = [row for row in claimed if row is not None]
            assert Counter(row.canonical_project_key for row in claimed) == {keys["A"]: 1, keys["B"]: 1}
            assert (await store.recover(now(clock))).pending_items == 4
            a = next(row for row in claimed if row.canonical_project_key == keys["A"])
            await finish(store, a)
            assert (await scheduling.claim_next("released-slot", lease_ms=1000)).canonical_project_key == keys["A"]

    @pytest.mark.asyncio
    async def test_canonical_choices_do_not_depend_on_submission_order(self, tmp_path):
        schedules = []
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            keys = await canonical_projects(backend, tmp_path / "identities", ("A", "B", "C"))
            module = scheduler_contract()
            for run, projects in enumerate((("A", "B", "C"), ("C", "B", "A"))):
                scheduling = module.BackgroundSchedulerV1(store,
                    module.BackgroundSchedulerConfigV1(4, 1, 1, 1), clock=lambda: now(clock))
                for project in (keys[label] for label in projects):
                    for n in range(3):
                        await ready(store, intent(clock, project, run * 3 + n), bound)
                sequence = []
                for _ in range(9):
                    row = await scheduling.claim_next("worker", lease_ms=1000)
                    assert row is not None
                    sequence.append(row.canonical_project_key)
                    await finish(store, row)
                assert Counter(sequence) == {keys[label]: 3 for label in ("A", "B", "C")}
                schedules.append(sequence)
        assert schedules[0] == schedules[1]

    @pytest.mark.asyncio
    async def test_retry_wait_and_project_cap_do_not_consume_peer_turn(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            models = required("scribe_mcp.background.models", "BackgroundTransitionOutcomeV1")
            await ready(store, intent(clock, "A", 0), bound)
            a = await scheduling.claim_next("held", lease_ms=1000)
            await store.transition(a.operation_id, a.state_version, a.fencing_token,
                models.BackgroundTransitionOutcomeV1("retry_wait", next_attempt_at=now(clock) + timedelta(seconds=2)))
            await ready(store, intent(clock, "B", 0), bound)
            await ready(store, intent(clock, "C", 0), bound)
            peers = []
            for _ in range(2):
                row = await scheduling.claim_next("peer", lease_ms=1000)
                peers.append(row.canonical_project_key)
                await finish(store, row)
            assert set(peers) == {"B", "C"}
            assert await scheduling.claim_next("not-due", lease_ms=1000) is None
            clock.advance(2000)
            assert (await scheduling.claim_next("due", lease_ms=1000)).operation_id == a.operation_id

    @pytest.mark.asyncio
    async def test_durable_lane_can_use_its_reserved_capacity(self, tmp_path):
        async with queue_world(tmp_path, concurrency=2) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            projects = await canonical_projects(backend, tmp_path / "identities", ("durable",))
            scheduling = module.BackgroundSchedulerV1(
                store,
                module.BackgroundSchedulerConfigV1(2, 1, 0, 2),
                clock=lambda: now(clock),
            )
            receipt = await ready(store, intent(clock, projects["durable"], 0, lane="durable"), bound)

            claimed = await scheduling.claim_next("durable-worker", lease_ms=1000)

            assert claimed is not None
            assert claimed.operation_id == receipt.operation_id
            snapshot = await store.recover(now(clock))
            assert [row.operation_id for row in snapshot.receipts if row.state == "leased"] == [
                receipt.operation_id
            ]

    @pytest.mark.asyncio
    async def test_durable_reserve_does_not_reduce_capacity_when_control_reserve_is_zero(self, tmp_path):
        async with queue_world(tmp_path, concurrency=3) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            projects = await canonical_projects(backend, tmp_path / "identities", ("A", "B", "C"))
            scheduling = module.BackgroundSchedulerV1(
                store,
                module.BackgroundSchedulerConfigV1(3, 1, 0, 2),
                clock=lambda: now(clock),
            )
            for ordinal, project in enumerate(projects.values()):
                await ready(store, intent(clock, project, ordinal, lane="durable"), bound)

            claims = [
                await scheduling.claim_next(f"durable-worker-{index}", lease_ms=1000)
                for index in range(3)
            ]

            assert all(claim is not None and claim.lane == "durable" for claim in claims)
            snapshot = await store.recover(now(clock))
            leased = [row for row in snapshot.receipts if row.state == "leased"]
            assert len(leased) == 3
            assert len({row.canonical_project_key for row in leased}) == 3

    @pytest.mark.asyncio
    async def test_larger_control_reserve_is_not_available_to_durable_lane(self, tmp_path):
        async with queue_world(tmp_path, concurrency=4) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            projects = await canonical_projects(backend, tmp_path / "identities", ("A", "B", "C", "D"))
            scheduling = module.BackgroundSchedulerV1(
                store,
                module.BackgroundSchedulerConfigV1(4, 1, 2, 0),
                clock=lambda: now(clock),
            )
            for ordinal, project in enumerate(projects.values()):
                await ready(store, intent(clock, project, ordinal, lane="durable"), bound)

            claims = [
                await scheduling.claim_next(f"durable-worker-{index}", lease_ms=1000)
                for index in range(4)
            ]

            assert all(claim is not None for claim in claims[:2])
            assert claims[2:] == [None, None]
            snapshot = await store.recover(now(clock))
            leased = [row for row in snapshot.receipts if row.state == "leased"]
            assert len(leased) == 2
            assert all(row.lane == "durable" for row in leased)
            assert len({row.canonical_project_key for row in leased}) == 2
            assert snapshot.pending_items == 4

    @pytest.mark.asyncio
    async def test_mixed_lane_reserves_and_project_caps_hold_at_each_lease_checkpoint(self, tmp_path):
        async with queue_world(tmp_path, concurrency=4) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            labels = ("control-a", "control-b", "durable-a", "durable-b", "heavy-a", "heavy-b", "heavy-c")
            projects = await canonical_projects(backend, tmp_path / "identities", labels)
            scheduling = module.BackgroundSchedulerV1(
                store,
                module.BackgroundSchedulerConfigV1(4, 1, 1, 1),
                clock=lambda: now(clock),
            )
            for ordinal, label in enumerate(labels):
                lane = label.split("-")[0]
                await ready(store, intent(clock, projects[label], ordinal, lane=lane), bound)

            claimed_ids = set()
            for index in range(4):
                claimed = await scheduling.claim_next(f"mixed-worker-{index}", lease_ms=1000)
                assert claimed is not None
                assert claimed.operation_id not in claimed_ids
                claimed_ids.add(claimed.operation_id)

                snapshot = await store.recover(now(clock))
                leased = [row for row in snapshot.receipts if row.state == "leased"]
                by_lane = Counter(row.lane for row in leased)
                by_project = Counter(row.canonical_project_key for row in leased)
                durable_pending = any(
                    row.state == "ready" and row.lane == "durable" for row in snapshot.receipts
                )
                control_reserve = max(0, 1 - by_lane["control"])
                durable_reserve = max(0, 1 - by_lane["durable"]) if durable_pending else 0

                assert len(leased) <= 4
                assert max(by_project.values(), default=0) <= 1
                assert by_lane["heavy"] <= 2
                assert len(leased) + control_reserve + durable_reserve <= 4

            assert len(claimed_ids) == 4

    @pytest.mark.asyncio
    async def test_worker_claim_metrics_keep_actual_ids_with_bounded_retention(self, tmp_path):
        async with queue_world(tmp_path, concurrency=4) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            labels = tuple(f"project-{index}" for index in range(16))
            projects = await canonical_projects(backend, tmp_path / "identities", labels)
            scheduling = module.BackgroundSchedulerV1(
                store,
                module.BackgroundSchedulerConfigV1(4, 1, 0, 0),
                clock=lambda: now(clock),
            )
            counts = Counter()
            for ordinal, label in enumerate(labels[:8]):
                await ready(store, intent(clock, projects[label], ordinal, lane="heavy"), bound)
                worker_id = f"worker-{ordinal % 2}"
                claimed = await scheduling.claim_next(worker_id, lease_ms=1000)
                assert claimed is not None
                counts[worker_id] += 1
                await finish(store, claimed)

            assert dict(scheduling.metrics_snapshot().worker_claims) == counts

            for ordinal, label in enumerate(labels[8:], start=8):
                await ready(store, intent(clock, projects[label], ordinal, lane="heavy"), bound)
                claimed = await scheduling.claim_next(f"rotating-worker-{ordinal}", lease_ms=1000)
                assert claimed is not None
                await finish(store, claimed)

            worker_claims = dict(scheduling.metrics_snapshot().worker_claims)
            assert 0 < len(worker_claims) <= 4
            assert set(worker_claims) <= {"worker-0", "worker-1"} | {
                f"rotating-worker-{ordinal}" for ordinal in range(8, 16)
            }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("durable_traffic", [False, True])
    @pytest.mark.parametrize("concurrency", [3, 4])
    async def test_full_heavy_lane_does_not_reset_project_turns(self, tmp_path, concurrency, durable_traffic):
        async with queue_world(tmp_path, concurrency=concurrency) as (clock, backend, store, scheduling, bound):
            for project in ("A", "B", "C"):
                for n in range(16):
                    await ready(store, intent(clock, project, n), bound)
            for n in range(16 if durable_traffic else 0):
                await ready(store, intent(clock, "D", n, lane="durable"), bound)
            held, starts = {"durable": [], "heavy": []}, Counter(A=0, B=0, C=0)

            def hold(row):
                held[row.lane].append(row)
                if row.lane == "heavy":
                    starts[row.canonical_project_key] += 1

            while (row := await scheduling.claim_next("fill", lease_ms=600000)) is not None:
                hold(row)
            for _ in range(12):
                # Each durable turn is decided while the heavy lane is full.
                for lane in ("durable", "heavy"):
                    if held[lane]:
                        await finish(store, held[lane].pop(0))
                        hold(await scheduling.claim_next("turn", lease_ms=600000))
                assert max(starts.values()) - min(starts.values()) <= 1, starts
                clock.advance(1000)
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 0

    @pytest.mark.asyncio
    async def test_full_heavy_lane_does_not_reset_project_credit(self, tmp_path):
        async with queue_world(tmp_path, concurrency=3) as (clock, backend, store, scheduling, bound):
            for n in range(12):
                await ready(store, intent(clock, "A", n), bound)
                await ready(store, intent(clock, "D", n, lane="durable"), bound)
            await ready(store, intent(clock, "B", 0, size=4 * 65536), bound)
            held = {}
            for _ in range(2):
                row = await scheduling.claim_next("fill", lease_ms=600000)
                held[row.lane] = row
            heavy = [held["heavy"].canonical_project_key]
            for _ in range(8):
                for lane in ("durable", "heavy"):
                    await finish(store, held.pop(lane))
                    row = await scheduling.claim_next("turn", lease_ms=600000)
                    held[row.lane] = row
                heavy.append(held["heavy"].canonical_project_key)
            assert "B" in heavy, heavy

    @pytest.mark.asyncio
    async def test_project_cap_block_does_not_rewind_the_project_ring(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            models = required("scribe_mcp.background.models", "BackgroundPartitionV1")
            for project in ("A", "B", "C", "D"):
                for n in range(2):
                    await ready(store, intent(clock, project, n), bound)
            for expected in ("A", "B"):
                row = await scheduling.claim_next("turn", lease_ms=1000)
                assert row.canonical_project_key == expected
                await finish(store, row)
            # C is next, then reaches its project cap through another lane.
            await ready(store, intent(clock, "C", 0, lane="control"), bound)
            assert await store.claim(models.BackgroundPartitionV1("C", "control"), "elsewhere", 1000)
            assert (await scheduling.claim_next("turn", lease_ms=1000)).canonical_project_key == "D"

    @pytest.mark.asyncio
    async def test_drained_project_does_not_rewind_the_project_ring(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            for project in ("A", "C"):
                for n in range(4):
                    await ready(store, intent(clock, project, n), bound)
            await ready(store, intent(clock, "B", 0), bound)
            served = []
            for turn in range(6):
                row = await scheduling.claim_next("turn", lease_ms=1000)
                served.append(row.canonical_project_key)
                await finish(store, row)
                if row.canonical_project_key == "B":
                    await ready(store, intent(clock, "B", turn + 1), bound)
            assert served == ["A", "B", "C"] * 2

    @pytest.mark.asyncio
    async def test_drained_lane_does_not_rewind_the_lane_ring(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            for n in range(4):
                await ready(store, intent(clock, "control", n, lane="control"), bound)
                await ready(store, intent(clock, "heavy", n), bound)
            await ready(store, intent(clock, "durable", 0, lane="durable"), bound)
            served = []
            for turn in range(6):
                row = await scheduling.claim_next("turn", lease_ms=1000)
                served.append(row.lane)
                await finish(store, row)
                if row.lane == "durable":
                    await ready(store, intent(clock, "durable", turn + 1, lane="durable"), bound)
            assert served == ["control", "durable", "heavy"] * 2

    @pytest.mark.asyncio
    async def test_starvation_window_runs_while_the_lane_is_full(self, tmp_path):
        async with queue_world(tmp_path, concurrency=3) as (clock, backend, store, scheduling, bound):
            for n in range(2):
                await ready(store, intent(clock, "A", n), bound)
            await ready(store, intent(clock, "B", 0), bound)
            assert (await scheduling.claim_next("holder", lease_ms=600000)).canonical_project_key == "A"
            clock.advance(5000)
            await ready(store, intent(clock, "D", 0, lane="durable"), bound)
            assert (await scheduling.claim_next("turn", lease_ms=600000)).lane == "durable"
            # B waited on the full lane; A's backlog is held only by its own cap.
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("control_reserve,durable_reserve", [(1, 1), (2, 0)])
    async def test_durable_and_heavy_leases_leave_the_control_reserve_free(
            self, tmp_path, control_reserve, durable_reserve):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 1, control_reserve, durable_reserve),
                clock=lambda: now(clock))
            for project, lane in (("d1", "durable"), ("d2", "durable"), ("h1", "heavy"), ("h2", "heavy")):
                await ready(store, intent(clock, project, 0, lane=lane), bound)
            claims = [await scheduling.claim_next(f"fill-{n}", lease_ms=1000) for n in range(4)]
            assert sum(row is not None for row in claims) == 4 - control_reserve
            await ready(store, intent(clock, "late", 0, lane="control"), bound)
            late = await scheduling.claim_next("late", lease_ms=1000)
            assert late is not None and late.lane == "control"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError, None])
    async def test_failed_store_claim_restores_the_turns(self, tmp_path, monkeypatch, error):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            for project in ("A", "B"):
                for n in range(2):
                    await ready(store, intent(clock, project, n), bound)
            await finish(store, await scheduling.claim_next("turn", lease_ms=1000))
            before = scheduling._scheduler_state()

            async def failing(*args, **kwargs):
                if error is not None:
                    raise error()
                return None

            monkeypatch.setattr(store, "claim", failing)
            if error is None:
                assert await scheduling.claim_next("turn", lease_ms=1000) is None
            else:
                with pytest.raises(error):
                    await scheduling.claim_next("turn", lease_ms=1000)
            assert scheduling._scheduler_state() == before

    @pytest.mark.asyncio
    async def test_control_traffic_does_not_take_the_heavy_lane_turn(self, tmp_path):
        async with queue_world(tmp_path, concurrency=2) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(2, 1, 1, 0), clock=lambda: now(clock))
            for n in range(12):
                await ready(store, intent(clock, "c", n, lane="control"), bound)
                await ready(store, intent(clock, "d", n, lane="durable"), bound)
            for n in range(3):
                await ready(store, intent(clock, "h", n), bound)
            held, served = [], Counter()

            async def claim():
                row = await scheduling.claim_next("turn", lease_ms=600000)
                if row is not None:
                    held.append(row)
                    served[row.lane] += 1
                return row

            while await claim() is not None:
                pass
            for _ in range(10):
                for lane in ("control", "durable"):
                    row = next((r for r in held if r.lane == lane), None)
                    if row is not None:
                        held.remove(row)
                        await finish(store, row)
                    await claim()
            assert served["heavy"] >= 1, served

    @pytest.mark.asyncio
    async def test_default_config_starts_the_heavy_jobs_under_steady_traffic(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            for n in range(30):
                await ready(store, intent(clock, "c", n, lane="control"), bound)
            for project in ("d0", "d1", "d2"):
                for n in range(12):
                    await ready(store, intent(clock, project, n, lane="durable"), bound)
            for n in range(3):
                await ready(store, intent(clock, "h", n), bound)
            held, served = [], Counter()

            async def fill():
                while (row := await scheduling.claim_next("turn", lease_ms=600000)) is not None:
                    held.append(row)
                    served[row.lane] += 1

            async def complete(lane):
                row = next((r for r in held if r.lane == lane), None)
                if row is not None:
                    held.remove(row)
                    await finish(store, row)
                await fill()

            await fill()
            await complete("control")
            await complete("heavy")
            for _ in range(6):
                await complete("control")
                await complete("durable")
            assert served["heavy"] == 2, served
            # One heavy project at cap one: the third job needs the second to end.
            await complete("heavy")
            for _ in range(6):
                await complete("control")
                await complete("durable")
            assert served["heavy"] == 3, served

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", [
        (2, 1, 1, 0), (3, 1, 1, 1), (4, 1, 1, 1), (5, 2, 1, 2), (4, 2, 1, 1)])
    async def test_random_orders_keep_turns_reserves_caps_and_gauges(self, shape):
        module = scheduler_contract()
        projects = {"control": ("a", "b"), "durable": ("b", "c", "d"), "heavy": ("d", "e", "f", "z")}
        unit = {("control", "a"), ("control", "b"), ("durable", "b"), ("heavy", "e"), ("heavy", "z")}
        unseen, wide, largest = ("heavy", "z"), ("heavy", "f"), 4
        for seed in range(SEED, SEED + 6):
            rng, clock, inject = random.Random(seed), ManualClock(), seed % 2 == 0
            quanta = {lane: rng.randint(1, 3) for lane in projects}
            weights = {name: rng.randint(1, 3) for name in "abcdefz"}
            config = module.BackgroundSchedulerConfigV1(*shape,
                control_quantum=quanta["control"], durable_quantum=quanta["durable"],
                heavy_quantum=quanta["heavy"], project_weights=tuple(weights.items()))
            double = QueueDouble(clock)
            scheduling = module.BackgroundSchedulerV1(double, config, clock=lambda: now(clock))

            def fault(key):
                draw = rng.random()
                if key == unseen or draw < 0.02:
                    return "nothing"
                if draw < 0.04:
                    return "raise"
                if inject and draw < 0.10 and key not in unit and key != wide:
                    # An older, larger job than the one costed is claimed.
                    double.add(*key, units=largest, created_at=EPOCH - timedelta(seconds=1))
                return None

            double.fault = fault
            waited, between, high = Counter(), {}, [0, 0, 0]
            since, marked, windows, unseen_from, unseen_marked = {}, set(), 0, now(clock), False
            reported = set()

            def truth():
                nonlocal windows
                at = now(clock)
                busy = Counter(row.canonical_project_key for row in double.live(at))
                servable = {row.canonical_project_key for row in double.claimable(at)
                            if busy[row.canonical_project_key] < config.max_project_concurrency}
                for name in tuple(since):
                    if name not in servable:
                        del since[name]
                        marked.discard(name)
                        reported.discard(name)
                for name in servable:
                    since.setdefault(name, at)
                    if at - since[name] >= timedelta(seconds=5) and name not in marked:
                        marked.add(name)
                        windows += 1

            def sample():
                rows = list(double.rows.values())
                values = (len(rows), sum(row.payload_bytes for row in rows), len(double.live(now(clock))))
                high[:] = [max(pair) for pair in zip(high, values)]

            def turn_bound(quantum, others):
                cost = 2 * largest - 1 if inject else largest
                return (math.ceil(cost / quantum) + 1) * sum(other + largest - 1 for other in others)

            def top_up():
                for lane, names in projects.items():
                    for name in names:
                        key = (lane, name)
                        queued = sum(row.state == "ready" and (row.lane, row.canonical_project_key) == key
                                     for row in double.rows.values())
                        if queued < (1 if key == unseen else 3) and (key == unseen or rng.random() < 0.3):
                            units = 1 if key in unit else rng.randint(1, largest)
                            if key == wide:
                                units = min(2, weights[name])
                            double.add(lane, name, units=units)

            top_up()
            truth()
            for step in range(300):
                where = f"seed={seed} shape={shape} quanta={quanta} weights={weights} step={step}"
                held, action = double.live(now(clock)), rng.random()
                if held and action < 0.55:
                    del double.rows[rng.choice(held).operation_id]
                elif held and action < 0.62:
                    row = rng.choice(held)
                    row.state, row.updated_at = "retry_wait", now(clock)
                    row.next_attempt_at = now(clock) + timedelta(milliseconds=100 * rng.randint(1, 20))
                elif action < 0.70:
                    queued = [row for row in double.rows.values() if row.state != "leased"
                              and (row.lane, row.canonical_project_key) != unseen]
                    if queued:
                        del double.rows[rng.choice(queued).operation_id]
                elif action < 0.82:
                    for _ in range(rng.choice((1, 5, 15, 60))):
                        clock.advance(100)
                        truth()
                elif action < 0.83:
                    await scheduling.recover()
                    sample()
                    waited.clear()
                    between.clear()
                    unseen_from, unseen_marked = now(clock), False
                    since.clear()
                    marked.clear()
                    reported.clear()
                top_up()
                truth()
                for _ in range(rng.choice((1, 1, 8))):
                    at = now(clock)
                    present = {(row.lane, row.canonical_project_key) for row in double.claimable(at)}
                    for key in tuple(waited):
                        if not any(key in (pair, pair[0]) for pair in present):
                            del waited[key]
                    double.refused.clear()
                    counted = scheduling.metrics_snapshot().starvation_windows_ge_5s
                    due = not unseen_marked and at - unseen_from >= timedelta(seconds=5)
                    ripe = {name for name, start in since.items()
                            if at - start >= timedelta(seconds=5) and name not in reported}
                    try:
                        row = await scheduling.claim_next("property", lease_ms=5000)
                        raised = False
                    except RuntimeError:
                        row, raised = None, True
                    metrics = scheduling.metrics_snapshot()
                    # No counted wait was shorter than five seconds, and the one
                    # project never served or capped is not missed.
                    assert metrics.starvation_windows_ge_5s <= windows, where
                    # One call observes twice; together it may count each such wait once.
                    assert metrics.starvation_windows_ge_5s - counted <= len(ripe), (where, ripe)
                    # Read only to learn which of the waits has now been counted.
                    reported |= scheduling._starved_projects
                    if due:
                        assert metrics.starvation_windows_ge_5s > counted, where
                        unseen_marked = True
                    if raised:
                        break
                    sample()
                    rows = list(double.rows.values())
                    assert (metrics.ready, metrics.retry_wait, metrics.leased, metrics.pending_items,
                            metrics.pending_bytes) == (
                        sum(value.state == "ready" for value in rows),
                        sum(value.state == "retry_wait" for value in rows),
                        sum(value.state == "leased" for value in rows), len(rows),
                        sum(value.payload_bytes for value in rows)), where
                    assert [metrics.item_high_water, metrics.byte_high_water,
                            metrics.concurrency_high_water] == high, where
                    served = None if row is None else (row.lane, row.canonical_project_key)
                    # Judge legality as it stood before this claim leased the row.
                    if row is not None:
                        lease = double.rows[row.operation_id]
                        state = lease.state
                        lease.state, expires = "ready", lease.lease_expires_at
                    legal = legal_partitions(double, config, at, double.refused)
                    if row is None:
                        assert not legal, (where, legal, double.refused)
                        break
                    lease.state, lease.lease_expires_at = state, expires
                    assert served in legal, (where, served, legal)
                    live = double.live(at)
                    lanes = Counter(value.lane for value in live)
                    assert len(live) <= config.global_concurrency, where
                    assert max(Counter(value.canonical_project_key for value in live).values()) <= (
                        config.max_project_concurrency), where
                    shared = config.global_concurrency - config.control_reserved_slots
                    assert lanes["durable"] + lanes["heavy"] <= shared, where
                    assert lanes["heavy"] <= max(0, shared - config.durable_reserved_slots), where

                    cost = row.payload_bytes // 65536
                    legal_lanes = {lane for lane, _ in legal}
                    # P1: cost given to others while an entry could have been served.
                    waited[row.lane] = waited[served] = 0
                    for lane in legal_lanes - {row.lane}:
                        waited[lane] += cost
                        assert waited[lane] <= turn_bound(quanta[lane],
                            [quanta[other] for other in projects if other != lane]), (where, lane)
                    for lane, name in legal - {served}:
                        if lane == row.lane:
                            waited[(lane, name)] += cost
                            assert waited[(lane, name)] <= turn_bound(weights[name],
                                [weights[other] for other in projects[lane] if other != name]), (where, name)
                    # P2: between two services of an entry that could always be served
                    # and owes nothing, another gets at most one turn with unit jobs,
                    # two when its jobs only fit its quantum.
                    for watched in ("control", wide, *sorted(unit - {unseen})):
                        lane_level = watched == "control"
                        if watched not in (legal_lanes if lane_level else legal):
                            between.pop(watched, None)
                            continue
                        if watched == (row.lane if lane_level else served):
                            between.pop(watched, None)
                            continue
                        if not lane_level and row.lane != watched[0]:
                            continue
                        other = row.lane if lane_level else row.canonical_project_key
                        total = between.setdefault(watched, Counter())
                        total[other] += cost
                        quantum = quanta[other] if lane_level else weights[other]
                        rounds = 2 if watched == wide and weights["f"] > 1 else 1
                        assert total[other] <= rounds * (quantum + largest - 1), (where, watched, other, total)
                    since.pop(row.canonical_project_key, None)
                    marked.discard(row.canonical_project_key)
                    reported.discard(row.canonical_project_key)
                    truth()

    @pytest.mark.asyncio
    async def test_unit_jobs_give_exactly_the_quantum_and_weight_in_every_turn(self):
        module = scheduler_contract()
        clock = ManualClock()
        double = QueueDouble(clock)
        scheduling = module.BackgroundSchedulerV1(double, module.BackgroundSchedulerConfigV1(4, 1, 1, 1,
            control_quantum=3, heavy_quantum=2, project_weights=(("A", 3), ("C", 2))),
            clock=lambda: now(clock))
        for lane, name in (("control", "x"), ("durable", "y"), ("heavy", "A"), ("heavy", "B"),
                           ("heavy", "C")):
            for _ in range(40):
                double.add(lane, name)
        lanes, heavy = [], []
        for _ in range(36):
            row = await scheduling.claim_next("share", lease_ms=60000)
            del double.rows[row.operation_id]
            lanes.append(row.lane[0])
            if row.lane == "heavy":
                heavy.append(row.canonical_project_key)
        assert "".join(lanes) == "cccdhh" * 6
        assert "".join(heavy) == "AAABCC" * 2

    @pytest.mark.asyncio
    async def test_mixed_job_costs_follow_quantum_and_weight_without_blocking(self):
        module = scheduler_contract()
        rng, clock = random.Random(SEED), ManualClock()
        double = QueueDouble(clock)
        quanta = {"control": 3, "durable": 1, "heavy": 2}
        weights = {"A": 3, "B": 1, "C": 2}
        scheduling = module.BackgroundSchedulerV1(double, module.BackgroundSchedulerConfigV1(4, 1, 1, 1,
            control_quantum=3, heavy_quantum=2, project_weights=tuple(weights.items())),
            clock=lambda: now(clock))
        partitions = (("control", "x"), ("durable", "y"), ("heavy", "A"), ("heavy", "B"), ("heavy", "C"))
        lanes, heavy = Counter(), Counter()
        for _ in range(1500):
            for lane, name in partitions:
                if sum((row.lane, row.canonical_project_key) == (lane, name)
                       for row in double.rows.values()) < 2:
                    double.add(lane, name, units=rng.randint(1, 4))
            row = await scheduling.claim_next("share", lease_ms=60000)
            del double.rows[row.operation_id]
            lanes[row.lane] += row.payload_bytes // 65536
            if row.lane == "heavy":
                heavy[row.canonical_project_key] += row.payload_bytes // 65536
        for served, divisor in ((lanes, quanta), (heavy, weights)):
            rates = [served[key] / divisor[key] for key in divisor]
            assert max(rates) / min(rates) < 1.05, served

    @pytest.mark.asyncio
    async def test_the_cost_of_the_claimed_job_is_charged(self):
        module = scheduler_contract()
        clock = ManualClock()
        double = QueueDouble(clock)
        scheduling = module.BackgroundSchedulerV1(double,
            module.BackgroundSchedulerConfigV1(4, 1, 1, 1), clock=lambda: now(clock))
        double.add("heavy", "A")
        # A unit job is costed; an older four-unit job arrives before the claim.
        double.fault = lambda key: double.add(*key, units=4, created_at=EPOCH - timedelta(seconds=1))
        row = await scheduling.claim_next("turn", lease_ms=60000)
        assert row.payload_bytes == 4 * 65536
        assert scheduling._lane_turns.credit == {"heavy": -3}
        assert scheduling._project_turns["heavy"].credit == {"A": -3}

    @pytest.mark.asyncio
    async def test_recover_leaves_no_turn_state(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            for lane in ("durable", "heavy"):
                for n in range(2):
                    await ready(store, intent(clock, lane, n, lane=lane), bound)
            for _ in range(2):
                assert await scheduling.claim_next("turn", lease_ms=600000) is not None
            assert scheduling._lane_turns.order and scheduling._project_turns
            await scheduling.recover()
            assert scheduling._lane_turns == scheduler_contract()._Turns()
            assert scheduling._project_turns == {}

    def test_a_new_entry_joins_at_the_back(self):
        turns = scheduler_contract()._Turns()
        turns.retain({"b"})
        turns.retain({"a", "b"})
        assert turns.order == ["b", "a"]

    def test_a_drained_entry_loses_its_credit(self):
        turns = scheduler_contract()._Turns()
        turns.retain({"a", "b"})
        turns.credit["a"] = 3
        turns.retain({"b"})
        turns.retain({"a", "b"})
        assert turns.credit["a"] == 0

    def test_skipped_rounds_leave_the_nearest_entry_one_short(self):
        turns = scheduler_contract()._Turns()
        turns.retain({"a", "b"})
        assert turns.choose({"a": 5, "b": 7}, lambda key: 1) == "a"
        assert turns.credit == {"a": 5, "b": 4}

    @pytest.mark.asyncio
    async def test_a_blocked_lane_keeps_its_place(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            models = required("scribe_mcp.background.models", "BackgroundPartitionV1")
            lanes = {"control": "c", "durable": "d", "heavy": "h"}
            for lane, project in lanes.items():
                for n in range(4):
                    await ready(store, intent(clock, project, n, lane=lane), bound)
            served = []
            # One lease of its own holds a project at its cap, so its lane sits out
            # this decision: durable, then heavy, then durable again.
            for blocked in ("durable", "heavy", "durable"):
                partition = models.BackgroundPartitionV1(lanes[blocked], blocked)
                held = await store.claim(partition, "elsewhere", 600000)
                row = await scheduling.claim_next("turn", lease_ms=600000)
                served.append(row.lane)
                await finish(store, row)
                await finish(store, held)
            assert served == ["control", "durable", "heavy"]

    @pytest.mark.asyncio
    async def test_capped_small_job_does_not_keep_its_lane_in_front(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            models = required("scribe_mcp.background.models", "BackgroundPartitionV1")
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 1, 1, 1, durable_quantum=2), clock=lambda: now(clock))
            bound = limits(size=8 << 20, project_size=4 << 20)
            await ready(store, intent(clock, "X", 0, lane="control"), bound)
            assert await store.claim(models.BackgroundPartitionV1("X", "control"), "elsewhere", 600000)
            await ready(store, intent(clock, "X", 0, lane="durable"), bound)
            await ready(store, intent(clock, "Y", 0, lane="durable"), bound)
            clock.advance(1)
            for n in range(1, 7):
                await ready(store, intent(clock, "Y", n, lane="durable", size=2 * 65536), bound)
            for n in range(6):
                await ready(store, intent(clock, "H", n), bound)
            served = []
            for _ in range(6):
                row = await scheduling.claim_next("turn", lease_ms=600000)
                served.append(row.lane)
                await finish(store, row)
            assert served.count("heavy") >= 2, served

    @pytest.mark.asyncio
    async def test_credit_saved_for_a_large_job_is_not_spent_in_one_burst(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            models = required("scribe_mcp.background.models", "BackgroundPartitionV1")
            bound = limits(size=1 << 23, project_size=1 << 22)
            await ready(store, intent(clock, "A", 0, size=8 * 65536), bound)
            for n in range(30):
                await ready(store, intent(clock, "c", n, lane="control"), bound)

            async def serve():
                row = await scheduling.claim_next("turn", lease_ms=600000)
                await finish(store, row)
                return row.lane

            assert [await serve() for _ in range(6)] == ["control"] * 6
            await ready(store, intent(clock, "A", 1, lane="control"), bound)
            assert await store.claim(models.BackgroundPartitionV1("A", "control"), "elsewhere", 600000)
            for n in range(10):
                await ready(store, intent(clock, "B", n), bound)
            served = "".join([(await serve())[0] for _ in range(10)])
            assert "hh" not in served, served

    @pytest.mark.asyncio
    async def test_an_open_turn_earns_no_second_quantum(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 1, 1, 1, heavy_quantum=2), clock=lambda: now(clock))
            bound = limits(size=1 << 23, project_size=1 << 22)
            for n in range(6):
                await ready(store, intent(clock, "A", n), bound)
            clock.advance(1)
            await ready(store, intent(clock, "A", 6, size=8 * 65536), bound)
            for n in range(20):
                await ready(store, intent(clock, "c", n, lane="control"), bound)
            served = []
            for _ in range(14):
                row = await scheduling.claim_next("turn", lease_ms=600000)
                served.append("H" if row.payload_bytes > 65536 else row.lane[0])
                await finish(store, row)
            # Six unit jobs leave no credit, so the large job needs four turns.
            assert "".join(served) == "chhchhchhccccH"

    @pytest.mark.asyncio
    async def test_a_wait_no_claim_call_saw_begin_is_counted(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            clock.advance(1000)
            await ready(store, intent(clock, "B", 0), bound)
            clock.advance(20000)
            assert await scheduling.claim_next("late", lease_ms=600000) is not None
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 1

    @pytest.mark.asyncio
    async def test_time_spent_at_the_project_cap_is_not_a_wait(self, tmp_path):
        async with queue_world(tmp_path, concurrency=3) as (clock, backend, store, scheduling, bound):
            await ready(store, intent(clock, "A", 0), bound)
            await ready(store, intent(clock, "B", 0), bound)
            first = await scheduling.claim_next("long", lease_ms=600000)
            assert first.canonical_project_key == "A"
            clock.advance(1000)
            await ready(store, intent(clock, "A", 1), bound)
            clock.advance(19000)
            await finish(store, first)
            clock.advance(100)
            # B really waited for the heavy slot; A was at its cap until now.
            assert (await scheduling.claim_next("next", lease_ms=600000)).canonical_project_key == "B"
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 1
            clock.advance(100)
            assert await scheduling.claim_next("full", lease_ms=600000) is None
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delay", [0, 1000])
    async def test_a_short_wait_after_a_long_job_is_not_counted(self, tmp_path, delay):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            await ready(store, intent(clock, "A", 0), bound)
            first = await scheduling.claim_next("long", lease_ms=600000)
            clock.advance(1000)
            await ready(store, intent(clock, "A", 1), bound)
            clock.advance(19000)
            await finish(store, first)
            clock.advance(delay)
            assert await scheduling.claim_next("next", lease_ms=600000) is not None
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 0

    @pytest.mark.asyncio
    async def test_a_failed_read_after_the_claim_keeps_the_cap_mark(self, tmp_path, monkeypatch):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            await ready(store, intent(clock, "A", 0), bound)
            recover, reads = store.recover, []

            async def failing_second_read(at):
                reads.append(at)
                if len(reads) == 2:
                    raise RuntimeError("read")
                return await recover(at)

            monkeypatch.setattr(store, "recover", failing_second_read)
            with pytest.raises(RuntimeError):
                await scheduling.claim_next("long", lease_ms=600000)
            clock.advance(1000)
            await ready(store, intent(clock, "A", 1), bound)
            clock.advance(19000)
            leased = next(row for row in (await recover(now(clock))).receipts if row.state == "leased")
            await finish(store, leased)
            assert await scheduling.claim_next("next", lease_ms=600000) is not None
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 0

    @pytest.mark.asyncio
    async def test_the_wait_after_a_slow_claim_starts_when_it_returned(self, tmp_path, monkeypatch):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 3, 0, 0), clock=lambda: now(clock))
            for n in range(2):
                await ready(store, intent(clock, "A", n), bound)
            claim = store.claim

            async def slow(*args, **kwargs):
                clock.advance(10000)
                return await claim(*args, **kwargs)

            monkeypatch.setattr(store, "claim", slow)
            assert await scheduling.claim_next("slow", lease_ms=600000) is not None
            clock.advance(4999)
            assert await scheduling.claim_next("next", lease_ms=600000) is not None
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 0

    @pytest.mark.asyncio
    async def test_service_ends_a_wait_also_below_a_higher_project_cap(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 3, 0, 0), clock=lambda: now(clock))
            for n in range(4):
                await ready(store, intent(clock, "A", n), bound)
            for wait, expected in ((5000, 1), (4999, 1), (5000, 2)):
                clock.advance(wait)
                assert await scheduling.claim_next("turn", lease_ms=600000) is not None
                assert scheduling.metrics_snapshot().starvation_windows_ge_5s == expected

    @pytest.mark.asyncio
    async def test_control_leaves_the_durable_reserve_only_while_durable_waits(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            module = scheduler_contract()
            scheduling = module.BackgroundSchedulerV1(store,
                module.BackgroundSchedulerConfigV1(4, 1, 1, 1, control_quantum=8), clock=lambda: now(clock))

            async def fill():
                rows = [await scheduling.claim_next(f"fill-{n}", lease_ms=600000) for n in range(4)]
                return [row for row in rows if row is not None]

            for n in range(4):
                await ready(store, intent(clock, f"c{n}", 0, lane="control"), bound)
            await ready(store, intent(clock, "d", 0, lane="durable"), bound)
            rows = await fill()
            assert Counter(row.lane for row in rows) == {"control": 3, "durable": 1}
            for row in rows:
                await finish(store, row)
            for n in range(4):
                await ready(store, intent(clock, f"e{n}", 0, lane="control"), bound)
            assert [row.lane for row in await fill()] == ["control"] * 4

    @pytest.mark.asyncio
    @pytest.mark.parametrize("durable,expected", [
        ("waiting", "durable"), ("absent", "heavy"), ("capped", "heavy")])
    async def test_heavy_leaves_a_slot_only_to_durable_work_that_can_be_served(
            self, tmp_path, durable, expected):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            for project in ("c1", "c2", "c3"):
                await ready(store, intent(clock, project, 0, lane="control"), bound)
            for n in range(2):
                await ready(store, intent(clock, "H", n), bound)
            rows = [await scheduling.claim_next("fill", lease_ms=600000) for _ in range(4)]
            assert [row.lane for row in rows] == ["control", "heavy", "control", "control"]
            await finish(store, rows[1])
            if durable != "absent":
                # c1 still holds its control lease, so its durable job cannot be served.
                project = "c1" if durable == "capped" else "d"
                await ready(store, intent(clock, project, 0, lane="durable"), bound)
            assert (await scheduling.claim_next("fifth", lease_ms=600000)).lane == expected

    @pytest.mark.asyncio
    async def test_a_claim_that_leased_then_raised_invents_no_wait(self, tmp_path, monkeypatch):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            await ready(store, intent(clock, "A", 0), bound)
            claim, leased = store.claim, []

            async def lease_then_raise(*args, **kwargs):
                leased.append(await claim(*args, **kwargs))
                raise RuntimeError("lost reply")

            monkeypatch.setattr(store, "claim", lease_then_raise)
            with pytest.raises(RuntimeError):
                await scheduling.claim_next("lost", lease_ms=600000)
            monkeypatch.setattr(store, "claim", claim)
            await ready(store, intent(clock, "A", 1), bound)
            clock.advance(20000)
            await finish(store, leased[0])
            assert await scheduling.claim_next("next", lease_ms=600000) is not None
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("waits,expected", [((4999,), 0), ((5000,), 1), ((5000, 15000), 1)])
    async def test_a_wait_that_ends_in_service_is_counted_once(self, tmp_path, waits, expected):
        async with queue_world(tmp_path, concurrency=3) as (clock, backend, store, scheduling, bound):
            for project in ("A", "B"):
                await ready(store, intent(clock, project, 0), bound)
            holder = await scheduling.claim_next("holder", lease_ms=600000)
            for index, wait in enumerate(waits):
                clock.advance(wait)
                if index < len(waits) - 1:
                    assert await scheduling.claim_next("blocked", lease_ms=600000) is None
            await finish(store, holder)
            assert (await scheduling.claim_next("turn", lease_ms=600000)).canonical_project_key == "B"
            assert scheduling.metrics_snapshot().starvation_windows_ge_5s == expected

    @pytest.mark.asyncio
    async def test_cancelled_large_job_leaves_no_credit_for_a_unit_burst(self, tmp_path):
        async with queue_world(tmp_path) as (clock, backend, store, scheduling, bound):
            models = required("scribe_mcp.background.models", "BackgroundTransitionOutcomeV1")
            big = await ready(store, intent(clock, "A", 0, size=6 * 65536), bound)
            clock.advance(1)
            for n in range(1, 10):
                await ready(store, intent(clock, "A", n), bound)
            for n in range(20):
                await ready(store, intent(clock, "B", n), bound)
            order = []
            for turn in range(12):
                if turn == 4:
                    current = await store.get(big.operation_id)
                    assert current.state == "ready"
                    await store.transition(current.operation_id, current.state_version,
                        current.fencing_token, models.BackgroundTransitionOutcomeV1("cancelled"))
                row = await scheduling.claim_next("turn", lease_ms=600000)
                order.append(row.canonical_project_key)
                await finish(store, row)
            assert "AA" not in "".join(order), order


class TestSBRWorker:
    def test_required_contract_is_present(self):
        module = worker_contract()
        assert {"worker_id", "scheduler", "store", "handler", "retry_policy", "lease_ms", "clock"} <= set(
            inspect.signature(module.BackgroundWorkerV1).parameters)

    @pytest.mark.asyncio
    async def test_seeded_retry_due_exhaustion_and_permanent_failure(self, tmp_path):
        worker_contract()
        async with queue_world(tmp_path, stage="worker") as (clock, backend, store, scheduling, bound):
            calls = []
            async def transient(row, probe):
                calls.append(row.attempt_count)
                return worker_contract().BackgroundExecutionOutcomeV1("transient_failure", error_code="TEMPORARY")
            row = await ready(store, intent(clock, "A", 0), bound)
            worker = make_worker("worker", scheduling, store, transient, clock)
            for attempt in range(1, 4):
                step = await worker.run_once()
                current = await store.get(row.operation_id)
                assert current.attempt_count == attempt
                if attempt < 3:
                    assert step.outcome == current.state == "retry_wait"
                    due = retry_policy().next_attempt_at(current, now=now(clock))
                    assert retry_policy().next_attempt_at(current, now=now(clock)) == due
                    assert current.next_attempt_at == due
                    assert (await worker.run_once()).outcome == "idle"
                    delay = int((current.next_attempt_at - now(clock)).total_seconds() * 1000)
                    assert 100 <= delay <= 417
                    clock.advance(delay + 1)
                else:
                    assert step.outcome == current.state == "failed_terminal"
            assert calls == [1, 2, 3]
            assert (await store.recover(now(clock))).pending_items == 0
            async def permanent(row, probe):
                return worker_contract().BackgroundExecutionOutcomeV1("permanent_failure", error_code="INVALID")
            second = await ready(store, intent(clock, "B", 0), bound)
            step = await make_worker("permanent", scheduling, store, permanent, clock).run_once()
            assert step.outcome == "failed_terminal"
            assert (await store.get(second.operation_id)).attempt_count == 1

    @pytest.mark.parametrize("commit_started", [False, True])
    @pytest.mark.asyncio
    async def test_leased_cancellation_respects_commit_barrier(self, tmp_path, commit_started):
        worker_contract()
        async with queue_world(tmp_path, stage="worker") as (clock, backend, store, scheduling, bound):
            gate, effects = CausalGate(), []
            async def handler(row, probe):
                if commit_started:
                    probe.mark_commit_started()
                await gate.hold()
                if not probe.is_cancel_requested() or commit_started:
                    effects.append((row.operation_id, row.canonical_project_key, row.payload_digest))
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            admitted = await ready(store, intent(clock, "A", 0), bound)
            worker = make_worker("worker", scheduling, store, handler, clock)
            task = asyncio.create_task(worker.run_once())
            try:
                await asyncio.wait_for(gate.entered.wait(), 3)
                worker.request_cancel(admitted.operation_id)
                gate.release.set()
                step = await task_result(task)
                receipt = await store.get(admitted.operation_id)
                assert step.outcome == receipt.state == ("succeeded" if commit_started else "cancelled")
                assert len(effects) == int(commit_started)
                assert (await store.recover(now(clock))).pending_items == 0
                if commit_started:
                    reconcile_receipt_effects([receipt], effects)
            finally:
                gate.release.set()
                await clean_tasks([task])

    @pytest.mark.asyncio
    async def test_worker_death_reclaim_rejects_late_completion(self, tmp_path):
        worker_contract()
        async with queue_world(tmp_path, stage="worker") as (clock, backend, store, scheduling, bound):
            gate, effects = CausalGate(), []
            async def old_handler(row, probe):
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="old")
            admitted = await ready(store, intent(clock, "A", 0), bound)
            task = asyncio.create_task(make_worker("old", scheduling, store, old_handler, clock).run_once())
            try:
                await asyncio.wait_for(gate.entered.wait(), 3)
                old = await store.get(admitted.operation_id)
                clock.advance(1001)
                async def fresh_handler(row, probe):
                    probe.mark_commit_started()
                    effects.append((row.operation_id, row.canonical_project_key, row.payload_digest))
                    return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="fresh")
                step = await make_worker("fresh", scheduling, store, fresh_handler, clock).run_once()
                assert step.outcome == "succeeded"
                completed = await store.get(admitted.operation_id)
                assert completed.fencing_token > old.fencing_token
                gate.release.set()
                assert (await task_result(task)).outcome == "stale_fence"
                assert await store.get(admitted.operation_id) == completed
                reconcile_receipt_effects([completed], effects)
            finally:
                gate.release.set()
                await clean_tasks([task])

    @pytest.mark.asyncio
    async def test_equal_capacity_worker_claims_differ_by_at_most_one(self, tmp_path):
        worker_contract()
        async with queue_world(tmp_path, stage="worker") as (clock, backend, store, scheduling, bound):
            effects, counts = [], Counter()
            async def handler(row, probe):
                probe.mark_commit_started()
                effects.append((row.operation_id, row.canonical_project_key, row.payload_digest))
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            for n in range(32):
                await ready(store, intent(clock, f"project-{n % 4}", n), bound)
            workers = [make_worker(f"worker-{i}", scheduling, store, handler, clock) for i in range(2)]
            async def consume(worker):
                for _ in range(32):
                    step = await worker.run_once()
                    if step.outcome == "idle":
                        return
                    assert step.outcome == "succeeded"
                    counts[step.worker_id] += 1
            await asyncio.wait_for(asyncio.gather(*(consume(worker) for worker in workers)), 3)
            assert sum(counts.values()) == 32
            assert len(counts) == 2
            assert max(counts.values()) - min(counts.values()) <= 1
            assert len(effects) == len({row[0] for row in effects}) == 32
            assert dict(scheduling.metrics_snapshot().worker_claims) == counts

    @pytest.mark.asyncio
    @pytest.mark.parametrize("malformed", [None, {"kind": "succeeded"}])
    async def test_malformed_handler_outcome_is_terminal_without_retry(self, tmp_path, malformed):
        worker_contract()
        async with queue_world(tmp_path, stage="worker") as (clock, backend, store, scheduling, bound):
            calls = []
            async def handler(row, probe):
                calls.append(row.operation_id)
                return malformed
            row = await ready(store, intent(clock, "A", 0), bound)
            step = await make_worker("malformed", scheduling, store, handler, clock).run_once()
            current = await store.get(row.operation_id)
            assert step.outcome == current.state == "failed_terminal"
            assert current.attempt_count == 1 and current.next_attempt_at is None
            assert calls == [row.operation_id]
            assert (await store.recover(now(clock))).pending_items == 0


class TestSBRService:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("handler_outcome,terminal", [("succeeded", "succeeded"),
        ("transient_failure", "retry_wait"), ("permanent_failure", "failed_terminal")])
    async def test_emitted_wait_runtime_retry_deadletter_and_project_retirement(
        self, tmp_path, monkeypatch, handler_outcome, terminal
    ):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            keys = await canonical_projects(backend, tmp_path / "identities", ("measured",))
            project = keys["measured"]
            claim_gate, run_gate, events = CausalGate(), CausalGate(), EmittedEvents()
            original_claim = store.claim
            async def held_claim(*args, **kwargs):
                await claim_gate.hold()
                return await original_claim(*args, **kwargs)
            monkeypatch.setattr(store, "claim", held_claim)
            async def handler(row, probe):
                await run_gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1(handler_outcome,
                    result_ref="effect" if terminal == "succeeded" else None,
                    error_code=None if terminal == "succeeded" else "BOUNDED_FAILURE")
            service = make_service(store, handler, clock, events, workers=1)
            await service.start()
            try:
                row = await service.submit(intent(clock, project, 0))
                await asyncio.wait_for(claim_gate.entered.wait(), 3)
                clock.advance(23)
                claim_gate.release.set()
                await asyncio.wait_for(run_gate.entered.wait(), 3)
                clock.advance(7)
                run_gate.release.set()
                await events.wait("run_time", terminal)
                actual = await store.get(row.operation_id)
                assert actual.state == terminal and actual.attempt_count == 1
                admission = assert_emission(events, "admission", "accepted", [1], durations=[0])[0]
                assert admission.canonical_project_key_hash and admission.canonical_project_key_hash != project
                assert_emission(events, "queue_wait", "claimed", [1], durations=[23])
                assert any(event.duration_ms == 23 for event in events
                           if event.kind == "oldest_eligible" and event.outcome == "observed")
                assert_emission(events, "run_time", terminal, [1], durations=[7])
                assert_emission(events, "worker_claim", "claimed", [1], durations=[None])
                assert_emission(events, "attempt", "started", [1], durations=[None])
                assert_emission(events, "project_service", "started", [1], durations=[None])
                assert_emission(events, "retry", "scheduled", [1] if terminal == "retry_wait" else [])
                assert_emission(events, "dead_letter", "failed_terminal", [1] if terminal == "failed_terminal" else [])
                scoped = [event for event in events if event.kind in
                    {"queue_wait", "run_time", "worker_claim", "attempt", "project_service", "retry", "dead_letter"}]
                assert all(event.lane == "heavy" and event.canonical_project_key_hash ==
                           admission.canonical_project_key_hash for event in scoped)
                assert all(event.observed_at in {EPOCH, EPOCH + timedelta(milliseconds=23),
                    EPOCH + timedelta(milliseconds=30)} for event in events)
                health = await service.health_snapshot()
                active = [event.value for event in events if event.kind == "active_workers" and event.outcome == "observed"]
                assert active and active[-1] == health.workers_active == 1
                if terminal == "retry_wait":
                    assert (await store.recover(now(clock))).pending_items == 1
                    assert sum(dict(health.metrics.project_service_starts).values()) == 1
                else:
                    assert (await store.recover(now(clock))).pending_items == 0
                    assert dict(health.metrics.project_service_starts) == {}
                assert_queue_events(events)
            finally:
                claim_gate.release.set()
                run_gate.release.set()
                await service.stop()

    @pytest.mark.asyncio
    async def test_real_five_second_eligibility_crossing_emits_once_and_counter_is_sensitive(self, tmp_path, monkeypatch):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            key = (await canonical_projects(backend, tmp_path / "identities", ("eligible",)))["eligible"]
            claim_gate, handler_gate, events = CausalGate(), CausalGate(), EmittedEvents()
            original_claim = store.claim
            async def held(*args, **kwargs):
                await claim_gate.hold()
                return await original_claim(*args, **kwargs)
            monkeypatch.setattr(store, "claim", held)
            async def handler(row, probe):
                await handler_gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events, workers=1)
            await service.start()
            try:
                row = await service.submit(intent(clock, key, 0))
                await asyncio.wait_for(claim_gate.entered.wait(), 3)
                eligible_at = now(clock)
                assert (await store.get(row.operation_id)).state in {"accepted", "ready"}
                clock.advance(4999)
                assert events.select("starvation", "window_ge_5s") == []
                clock.advance(1)
                measured_age = int((now(clock) - eligible_at).total_seconds() * 1000)
                assert measured_age == 5000
                claim_gate.release.set()
                await asyncio.wait_for(handler_gate.entered.wait(), 3)
                await events.wait("starvation", "window_ge_5s")
                assert_emission(events, "starvation", "window_ge_5s", [1], durations=[None])
                assert_emission(events, "queue_wait", "claimed", [1], durations=[measured_age])
                assert any(event.duration_ms == measured_age for event in events
                           if event.kind == "oldest_eligible" and event.outcome == "observed")
                assert (await service.health_snapshot()).metrics.starvation_windows_ge_5s == 1
                # The same immutable oracle must reject this genuinely observed
                # boundary; a permanently-zero producer counter cannot hide it.
                metadata = SwarmRunMetadata("source-tree", SEED, {}, {}, background_queue={
                    "fairness_samples": ({"lead_units": 0, "eligible_peer_share": 0.5,
                                          "starvation_ms": measured_age},)})
                assert reconcile_exact_effects([], [], metadata=metadata).verdict == "FAIL"
                await service.health_snapshot()
                assert len(events.select("starvation", "window_ge_5s")) == 1
            finally:
                claim_gate.release.set()
                handler_gate.release.set()
                await service.stop()

    @pytest.mark.asyncio
    async def test_emitted_expired_lease_and_stale_attempt_have_exact_deltas(self, tmp_path):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            events, old_gate, fresh_done, effects = EmittedEvents(), CausalGate(), asyncio.Event(), []
            async def handler(row, probe):
                if row.attempt_count == 1:
                    await old_gate.hold()
                else:
                    probe.mark_commit_started()
                    effects.append((row.operation_id, row.canonical_project_key, row.payload_digest))
                    fresh_done.set()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            key = (await canonical_projects(backend, tmp_path / "identities", ("fenced",)))["fenced"]
            service = make_service(store, handler, clock, events, workers=2)
            await service.start()
            try:
                row = await service.submit(intent(clock, key, 0))
                await asyncio.wait_for(old_gate.entered.wait(), 3)
                old = await store.get(row.operation_id)
                clock.advance(1001)
                await asyncio.wait_for(fresh_done.wait(), 3)
                await events.wait("run_time", "succeeded")
                final = await store.get(row.operation_id)
                assert final.state == "succeeded" and final.fencing_token > old.fencing_token
                old_gate.release.set()
                await events.wait("fence", "stale_fence")
                assert_emission(events, "lease", "expired", [1], durations=[None])
                assert_emission(events, "fence", "stale_fence", [1], durations=[None])
                assert_emission(events, "run_time", "stale_fence", [1], durations=[1001])
                assert_emission(events, "run_time", "succeeded", [1], durations=[0])
                assert_emission(events, "worker_claim", "claimed", [1, 1])
                assert_emission(events, "attempt", "started", [1, 1])
                assert await store.get(row.operation_id) == final
                reconcile_receipt_effects([final], effects)
                assert (await store.recover(now(clock))).pending_items == 0
            finally:
                old_gate.release.set()
                await service.stop()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shutdown", [False, True])
    async def test_storage_admission_overlaps_cancel_or_shutdown(self, tmp_path, monkeypatch, shutdown):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            admission_gate, effect_gate, events, effects = CausalGate(), CausalGate(), EmittedEvents(), []
            original_admit = store.admit
            async def held_admit(*args, **kwargs):
                await admission_gate.hold()
                return await original_admit(*args, **kwargs)
            monkeypatch.setattr(store, "admit", held_admit)
            async def handler(row, probe):
                await effect_gate.hold()
                if not probe.is_cancel_requested():
                    probe.mark_commit_started()
                    effects.append((row.operation_id, row.canonical_project_key, row.payload_digest))
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events, workers=1)
            await service.start()
            row_intent = intent(clock, "admission-race", 0)
            submitting = asyncio.create_task(service.submit(row_intent))
            stopping = None
            try:
                await asyncio.wait_for(admission_gate.entered.wait(), 3)
                assert not submitting.done() and await store.get(row_intent.operation_id) is None
                if shutdown:
                    stopping = asyncio.create_task(service.stop(admission_close=True, drain_deadline_ms=100))
                    await events.wait("lifecycle", "draining")
                    assert not stopping.done()
                    with pytest.raises(service_contract().BackgroundServiceShuttingDownError):
                        await service.submit(intent(clock, "rejected-after-close", 1))
                else:
                    # Cancellation runs while the actual durable admission is
                    # suspended, rather than as an unrelated earlier call.
                    with pytest.raises(service_contract().BackgroundOperationNotFoundError):
                        await service.cancel(row_intent.operation_id, expected_state_version=1)
                clock.advance(17)
                admission_gate.release.set()
                admitted = await task_result(submitting)
                assert admitted.operation_id == row_intent.operation_id
                if shutdown:
                    effect_gate.release.set()
                    clock.advance(101)
                    stopped = await task_result(stopping)
                    assert_emission(events, "shutdown", "admitted", [1])
                    assert_emission(events, "shutdown", "deadline_exceeded", [int(stopped.deadline_exceeded)])
                    for field in ("drained", "checkpointed", "cancelled_retryable", "remaining_recoverable", "workers_stopped"):
                        assert_emission(events, "shutdown", field, [getattr(stopped, field)])
                    assert await store.get(admitted.operation_id) is not None
                    assert effects == []
                else:
                    current = await service.get_status(admitted.operation_id)
                    cancelled = await service.cancel(current.operation_id, expected_state_version=current.state_version)
                    effect_gate.release.set()
                    await events.wait("cancellation", "cancelled")
                    final = await service.get_status(admitted.operation_id)
                    assert final.state == "cancelled" and effects == []
                    before = await store.recover(now(clock))
                    assert before.pending_items == before.pending_bytes == 0
                    await service.cancel(final.operation_id, expected_state_version=final.state_version)
                    assert await store.recover(now(clock)) == before
                    assert_emission(events, "cancellation", "requested", [1])
                    assert_emission(events, "cancellation", "cancelled", [1])
                assert_emission(events, "admission", "accepted", [1], durations=[17])
                assert_queue_events(events)
            finally:
                admission_gate.release.set()
                effect_gate.release.set()
                await clean_tasks([submitting] + ([stopping] if stopping is not None else []))
                await service.stop()

    @pytest.mark.asyncio
    async def test_rejected_projects_do_not_accumulate_metric_labels_and_drained_labels_retire(self, tmp_path):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            keys = await canonical_projects(backend, tmp_path / "identities", [f"canonical-{n}" for n in range(17)])
            gate, events = CausalGate(), EmittedEvents()
            async def handler(row, probe):
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events, bound=limits(items=1, size=64), workers=1)
            await service.start()
            try:
                accepted = await service.submit(intent(clock, keys["canonical-0"], 0))
                await asyncio.wait_for(gate.entered.wait(), 3)
                for n in range(1, 17):
                    with pytest.raises(service_contract().BackgroundQueueBusyError) as busy:
                        await service.submit(intent(clock, keys[f"canonical-{n}"], n))
                    assert events.select("retry_after", "busy")[-1].value == busy.value.retry_after_ms
                    active = dict((await service.health_snapshot()).metrics.project_service_starts)
                    assert set(active) == {keys["canonical-0"]}
                gate.release.set()
                await events.wait("run_time", "succeeded")
                assert (await service.get_status(accepted.operation_id)).state == "succeeded"
                assert dict((await service.health_snapshot()).metrics.project_service_starts) == {}
                assert_emission(events, "admission", "accepted", [1])
                assert_emission(events, "admission", "busy", [1] * 16)
                assert len(events.select("retry_after", "busy")) == 16
                raw = json.dumps([asdict(event) for event in events], default=str)
                assert all(key not in raw for key in keys.values())
                assert all(f"canonical-{n}" not in raw for n in range(17))
            finally:
                gate.release.set()
                await service.stop()

    def test_required_contract_is_present(self):
        module = service_contract()
        exported = required("scribe_mcp.background", "BackgroundIntentV1", "BackgroundJobServiceV1")
        models = required("scribe_mcp.background.models", "BackgroundOperationIntentV1")
        assert exported.BackgroundIntentV1 is models.BackgroundOperationIntentV1
        assert exported.BackgroundJobServiceV1 is module.BackgroundJobServiceV1

    @pytest.mark.parametrize("kind,outcome", [(k, o) for k, outcomes in EVENT_PAIRS.items() for o in outcomes])
    def test_closed_telemetry_pairs_accept_exact_declared_fields(self, kind, outcome):
        module = service_contract()
        duration, value = event_numbers(kind)
        event = module.BackgroundQueueEventV1(kind, EPOCH, None, outcome, None, duration, value)
        assert (event.kind, event.outcome) == (kind, outcome)
        assert_queue_events([event])

    @pytest.mark.parametrize("kind,outcome", [("unbounded-user-input", "accepted"),
        ("admission", "unbounded-error"), ("admission", "stopped"), ("lifecycle", "accepted")])
    def test_invalid_telemetry_pair_refuses_before_sink_delivery(self, kind, outcome):
        module = service_contract()
        sink = []
        with pytest.raises(ValueError):
            sink.append(module.BackgroundQueueEventV1(kind, EPOCH, None, outcome, None, 1, 1))
        assert sink == []

    @pytest.mark.parametrize("field,value", [("value", -1), ("value", True), ("value", 1.5),
        ("duration_ms", -1), ("duration_ms", True), ("duration_ms", 0.5),
        ("observed_at", datetime(2026, 9, 27))])
    def test_telemetry_rejects_ambiguous_numbers_and_naive_time(self, field, value):
        module = service_contract()
        values = dict(kind="admission", observed_at=EPOCH, lane="durable", outcome="accepted",
                      canonical_project_key_hash="a" * 64, duration_ms=1, value=1)
        values[field] = value
        with pytest.raises(ValueError):
            module.BackgroundQueueEventV1(**values)

    @pytest.mark.asyncio
    async def test_cancellation_before_admission_and_queued_releases_capacity_once(self, tmp_path):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            gate, events = CausalGate(), []
            async def handler(row, probe):
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events, workers=1)
            await service.start()
            try:
                with pytest.raises(service_contract().BackgroundOperationNotFoundError):
                    await service.cancel("not-admitted", expected_state_version=1)
                assert await store.get("not-admitted") is None
                first = await service.submit(intent(clock, "A", 0))
                await asyncio.wait_for(gate.entered.wait(), 3)
                queued = await service.submit(intent(clock, "A", 1))
                current = await service.get_status(queued.operation_id)
                assert current.state in {"accepted", "ready"}
                cancelled = await service.cancel(current.operation_id, expected_state_version=current.state_version)
                assert cancelled.state == "cancelled"
                before = await store.recover(now(clock))
                assert before.pending_items == 1 and before.pending_bytes == 64
                repeated = await service.cancel(cancelled.operation_id, expected_state_version=cancelled.state_version)
                assert repeated == cancelled
                assert await store.recover(now(clock)) == before
                assert (await service.get_status(first.operation_id)).state == "leased"
            finally:
                gate.release.set()
                await service.stop()

    @pytest.mark.asyncio
    async def test_global_event_gauges_equal_durable_counts_and_bytes(self, tmp_path):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            gate, events = CausalGate(), []
            async def handler(row, probe):
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events, workers=1)
            await service.start()
            try:
                for n in range(3):
                    await service.submit(intent(clock, f"project-{n}", n))
                await asyncio.wait_for(gate.entered.wait(), 3)
                snapshot = await store.recover(now(clock))
                for kind, field in (("queue_items", "pending_items"), ("queue_bytes", "pending_bytes")):
                    latest = {}
                    for event in events:
                        if event.kind == kind and event.canonical_project_key_hash is None:
                            latest[event.outcome] = event.value
                    assert set(latest) == {"accepted", "ready", "leased", "retry_wait"}
                    assert sum(latest.values()) == getattr(snapshot, field)
                    for state in latest:
                        rows = [row for row in snapshot.receipts if row.state == state]
                        assert latest[state] == (len(rows) if kind == "queue_items" else sum(row.payload_bytes for row in rows))
                assert sum(event.kind == "admission" and event.outcome == "accepted" for event in events) == 3
                assert sum(event.kind == "worker_claim" for event in events) == 1
                assert sum(event.kind == "attempt" for event in events) == 1
                assert_queue_events(events)
            finally:
                gate.release.set()
                await service.stop()

    @pytest.mark.asyncio
    async def test_retry_wait_cancellation_is_terminal_and_releases_once(self, tmp_path):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            scheduled = asyncio.Event()
            class Events(list):
                def append(self, event):
                    super().append(event)
                    if (event.kind, event.outcome) == ("retry", "scheduled"):
                        scheduled.set()
            events = Events()
            async def handler(row, probe):
                return worker_contract().BackgroundExecutionOutcomeV1("transient_failure", error_code="TEMPORARY")
            service = make_service(store, handler, clock, events, workers=1)
            await service.start()
            try:
                accepted = await service.submit(intent(clock, "A", 0))
                await asyncio.wait_for(scheduled.wait(), 3)
                current = await service.get_status(accepted.operation_id)
                assert current.state == "retry_wait" and current.attempt_count == 1
                cancelled = await service.cancel(current.operation_id, expected_state_version=current.state_version)
                assert cancelled.state == "cancelled"
                assert (await store.recover(now(clock))).pending_items == 0
                repeated = await service.cancel(cancelled.operation_id, expected_state_version=cancelled.state_version)
                assert repeated == cancelled
                assert sum((event.kind, event.outcome) == ("cancellation", "cancelled") for event in events) == 1
            finally:
                await service.stop()

    @pytest.mark.parametrize("item_limit,byte_limit", [(7, 448), (32, 448), (7, 2048)])
    @pytest.mark.asyncio
    async def test_32_admissions_last_item_and_byte_slot_are_atomic(self, tmp_path, item_limit, byte_limit):
        service_contract()
        bound = limits(items=item_limit, size=byte_limit, project_items=32, project_size=2048)
        async with queue_world(tmp_path, stage="service", bound=bound) as (clock, backend, store, scheduling, bound):
            gate, events, tasks = CausalGate(), [], []
            async def handler(row, probe):
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events, bound=bound)
            await service.start()
            try:
                tasks = [asyncio.create_task(service.submit(intent(clock, f"project-{n % 3}", n)))
                         for n in range(32)]
                results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
                receipts = [r for r in results if not isinstance(r, BaseException)]
                busy = [r for r in results if isinstance(r, service_contract().BackgroundQueueBusyError)]
                assert len(receipts) == 7 and len(busy) == 25
                assert all(r.retry_after_ms > 0 for r in busy)
                assert_emission(events, "retry_after", "busy", [r.retry_after_ms for r in busy],
                                durations=[None] * len(busy))
                assert_emission(events, "admission", "busy", [1] * len(busy))
                snapshot = await store.recover(now(clock))
                assert {r.operation_id for r in receipts} == {r.operation_id for r in snapshot.receipts}
                assert snapshot.pending_items == 7 and snapshot.pending_bytes == 448
                metrics = (await service.health_snapshot()).metrics
                assert metrics.item_high_water == 7 and metrics.byte_high_water == 448
                for outcome, maximum in (("items", 7), ("bytes", 448)):
                    observed = [event.value for event in events if event.kind == "high_water" and
                                event.outcome == outcome and event.canonical_project_key_hash is None]
                    assert observed and max(observed) == maximum
                concurrent = [event.value for event in events if event.kind == "high_water" and
                              event.outcome == "concurrency" and event.canonical_project_key_hash is None]
                assert concurrent and max(concurrent) == metrics.concurrency_high_water
                assert max(concurrent) <= 2
            finally:
                gate.release.set()
                await clean_tasks(tasks)
                await service.stop()

    @pytest.mark.parametrize("project_items,project_bytes", [(1, 4096), (32, 64)])
    @pytest.mark.asyncio
    async def test_per_project_item_and_byte_limits_preserve_peer_capacity(self, tmp_path, project_items, project_bytes):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            gate, events = CausalGate(), []
            async def handler(row, probe):
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            bound = limits(project_items=project_items, project_size=project_bytes)
            service = make_service(store, handler, clock, events, bound=bound)
            await service.start()
            try:
                a = await service.submit(intent(clock, "A", 0))
                with pytest.raises(service_contract().BackgroundQueueBusyError):
                    await service.submit(intent(clock, "A", 1))
                b = await service.submit(intent(clock, "B", 0))
                snapshot = await store.recover(now(clock))
                assert {r.operation_id for r in snapshot.receipts} == {a.operation_id, b.operation_id}
                assert snapshot.pending_items == 2 and snapshot.pending_bytes == 128
            finally:
                gate.release.set()
                await service.stop()

    @pytest.mark.asyncio
    async def test_duplicate_conflict_busy_shutdown_and_status_cas(self, tmp_path):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            gate, events = CausalGate(), []
            async def handler(row, probe):
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events, bound=limits(items=1, size=64))
            await service.start()
            try:
                submitted = intent(clock, "A", 0)
                first = await service.submit(submitted)
                duplicate = await service.submit(submitted)
                assert duplicate.operation_id == first.operation_id
                assert (await store.recover(now(clock))).pending_items == 1
                with pytest.raises(service_contract().BackgroundDigestConflictError):
                    await service.submit(replace(submitted, payload_digest="f" * 64))
                start = perf_counter()
                with pytest.raises(service_contract().BackgroundQueueBusyError) as busy:
                    await service.submit(intent(clock, "B", 0))
                assert busy.value.retry_after_ms > 0
                assert (perf_counter() - start) * 1000 <= 500
                current = await service.get_status(first.operation_id)
                models = required("scribe_mcp.background.models", "BackgroundStateVersionConflictError")
                with pytest.raises(models.BackgroundStateVersionConflictError):
                    await service.cancel(first.operation_id, expected_state_version=current.state_version + 10)
                assert (await service.get_status(first.operation_id)).operation_id == first.operation_id
                with pytest.raises(service_contract().BackgroundOperationNotFoundError):
                    await service.get_status("missing-operation")
            finally:
                gate.release.set()
                stopped = await service.stop()
            assert stopped.admission_closed
            with pytest.raises(service_contract().BackgroundServiceShuttingDownError):
                await service.submit(intent(clock, "C", 0))

    @pytest.mark.asyncio
    async def test_foreground_ack_status_cancel_budget_and_event_counts(self, tmp_path):
        service_contract()
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            events, elapsed = [], {"submit": [], "status": [], "cancel": []}
            async def handler(row, probe):
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events)
            await service.start()
            try:
                async def foreground(n):
                    start = perf_counter()
                    row = await service.submit(intent(clock, f"project-{n % 4}", n))
                    elapsed["submit"].append((perf_counter() - start) * 1000)
                    start = perf_counter()
                    status = await service.get_status(row.operation_id)
                    elapsed["status"].append((perf_counter() - start) * 1000)
                    assert status.operation_id == row.operation_id
                    start = perf_counter()
                    models = required("scribe_mcp.background.models", "BackgroundStateVersionConflictError")
                    try:
                        await service.cancel(row.operation_id, expected_state_version=status.state_version)
                    except models.BackgroundStateVersionConflictError:
                        changed = await service.get_status(row.operation_id)
                        assert changed.state_version > status.state_version
                    elapsed["cancel"].append((perf_counter() - start) * 1000)
                await asyncio.wait_for(asyncio.gather(*(foreground(n) for n in range(32))), 3)
                # Standard-library quantiles keep the original p95 budget and
                # separate profiles so status cannot conceal slow admission.
                for operation, samples in elapsed.items():
                    assert len(samples) == 32
                    assert quantiles(samples, n=20, method="inclusive")[-1] <= 500, {
                        "profile": "ephemeral-sqlite-32-callers", "operation": operation, "raw_ms": samples}
                health = await service.health_snapshot()
                assert health.accepted_receipts == 32
                assert sum(event.kind == "admission" and event.outcome == "accepted" for event in events) == 32
                blob = json.dumps([{key: getattr(event, key) for key in (
                    "kind", "observed_at", "lane", "outcome", "canonical_project_key_hash", "duration_ms", "value")}
                    for event in events], default=str)
                assert all(f"project-{i}" not in blob for i in range(4))
                assert all(intent(clock, f"project-{n % 4}", n).operation_id not in blob for n in range(32))
                assert_queue_events(events)
            finally:
                shutdown = await service.stop()
            assert sum(e.kind == "lifecycle" and e.outcome == "stopped" for e in events) == 1
            before = len(events)
            await service.stop()
            assert len(events) == before
            for field in ("drained", "checkpointed", "cancelled_retryable", "remaining_recoverable", "workers_stopped"):
                assert sum(e.value for e in events if e.kind == "shutdown" and e.outcome == field) == getattr(shutdown, field)


class TestSBRLifecycle:
    def test_required_contract_is_present(self):
        server = lifecycle_contract()
        assert "startup_profile" in inspect.signature(server._startup).parameters
        assert "persistent" in inspect.signature(server.schedule_background_task).parameters

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state,accepting,workers", [("starting", False, 0), ("running", True, 2),
        ("degraded", False, 0), ("draining", False, 2), ("stopped", False, 0)])
    async def test_health_projection_of_canonical_service_states_is_bounded_and_redacted(
        self, tmp_path, monkeypatch, test_agent, state, accepting, workers
    ):
        server = lifecycle_contract()
        service_contract()
        async with world(tmp_path, monkeypatch, test_agent):
            (tmp_path / "health").mkdir()
            async with queue_world(tmp_path / "health", stage="service") as (clock, backend, store, scheduling, bound):
                async def handler(row, probe):
                    return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
                service = make_service(store, handler, clock, [])
                observed = await service.health_snapshot()
                metrics = type(observed.metrics)(**({key: getattr(observed.metrics, key) for key in (
                    "ready", "retry_wait", "leased", "pending_items", "pending_bytes", "item_high_water",
                    "byte_high_water", "concurrency_high_water", "starvation_windows_ge_5s",
                    "project_service_starts", "worker_claims")} | {
                        "project_service_starts": (("private-canonical-project", 1),)}))
                canonical = type(observed)(state=state, accepting=accepting, workers_active=workers, metrics=metrics,
                    accepted_receipts=observed.accepted_receipts, recovered_receipts=observed.recovered_receipts,
                    stale_fence_rejections=observed.stale_fence_rejections,
                    drain_deadline_exceeded=observed.drain_deadline_exceeded)
                # This is a projection test: the external C09 dependency supplies
                # its canonical DTO; the health tool/serializer remains real.
                monkeypatch.setattr(server, "get_background_job_service_health", lambda: canonical)
                tool = required("scribe_mcp.tools.health_check", "health_check")
                result = payload(await tool.health_check(agent=test_agent))
                component = result["components"]["background_job_service"]
                def dictionaries(value):
                    if isinstance(value, dict):
                        yield value
                        for child in value.values():
                            yield from dictionaries(child)
                    elif isinstance(value, list):
                        for child in value:
                            yield from dictionaries(child)
                states = [value for value in dictionaries(component) if "state" in value and "accepting" in value]
                assert len(states) == 1
                projected = states[0]
                assert projected["state"] == state and projected["accepting"] is accepting
                assert projected["workers_active"] == workers
                for key in ("accepted_receipts", "recovered_receipts", "stale_fence_rejections", "drain_deadline_exceeded"):
                    assert projected[key] == getattr(canonical, key)
                serialized = json.dumps(component, default=str)
                assert "private-canonical-project" not in serialized
                assert str(tmp_path) not in serialized
                assert not {"operation_id", "payload", "caller_session_key", "authorization_evidence"} & set().union(
                    *(set(value) for value in dictionaries(component)))

    @pytest.mark.asyncio
    async def test_server_recovers_starts_once_and_stops_before_backend_close(self, tmp_path, monkeypatch, test_agent):
        server = lifecycle_contract()
        module = service_contract()
        store_module = required("scribe_mcp.background.store", "BackgroundReceiptStoreV1")
        sqlite = required("scribe_mcp.storage.sqlite", "SQLiteStorage")
        timeline = []
        admission_probe = {"service": None, "checked": False}
        original_start = module.BackgroundJobServiceV1.start
        original_stop = module.BackgroundJobServiceV1.stop
        original_recover = store_module.BackgroundReceiptStoreV1.recover
        original_close = sqlite.SQLiteStorage.close
        async def observed_start(service, *args, **kwargs):
            timeline.append("start-enter")
            admission_probe["service"] = service
            result = await original_start(service, *args, **kwargs)
            timeline.append("start-return")
            return result
        async def observed_recover(store, *args, **kwargs):
            if not admission_probe["checked"] and admission_probe["service"] is not None:
                admission_probe["checked"] = True
                with pytest.raises(module.BackgroundServiceShuttingDownError):
                    await admission_probe["service"].submit(intent(ManualClock(), "closed-probe", 0, lane="control"))
            result = await original_recover(store, *args, **kwargs)
            timeline.append("recovered")
            return result
        async def observed_stop(service, *args, **kwargs):
            timeline.append("stop-enter")
            assert kwargs.get("admission_close", True) is True
            result = await original_stop(service, *args, **kwargs)
            assert result.admission_closed
            timeline.append("stop-return")
            return result
        async def observed_close(backend, *args, **kwargs):
            timeline.append("backend-close")
            return await original_close(backend, *args, **kwargs)
        baseline = set(asyncio.all_tasks())
        async with world(tmp_path, monkeypatch, test_agent) as observed:
            monkeypatch.setattr(module.BackgroundJobServiceV1, "start", observed_start)
            monkeypatch.setattr(module.BackgroundJobServiceV1, "stop", observed_stop)
            monkeypatch.setattr(store_module.BackgroundReceiptStoreV1, "recover", observed_recover)
            monkeypatch.setattr(sqlite.SQLiteStorage, "close", observed_close)
            monkeypatch.setattr(server, "_startup_complete", False)
            monkeypatch.setattr(server, "_transport_shutdown_phase", "running")
            monkeypatch.setattr(server, "_transport_inflight_operations", 0)
            monkeypatch.setattr(server, "_transport_shutdown_lock", asyncio.Lock())
            monkeypatch.setattr(server, "background_tasks", set())
            monkeypatch.setattr(server, "app", SimpleNamespace(state=SimpleNamespace()))
            for name in ("agent_context_manager", "agent_identity"):
                monkeypatch.setattr(server, name, getattr(server, name))
            monkeypatch.setattr(server, "settings", replace(observed.settings, object_store_url=None,
                object_store_key=None, allow_network=False))
            try:
                await asyncio.wait_for(server._startup(startup_profile="tool_probe"), 3)
                service = server.get_background_job_service()
                assert service is not None
                await server._startup(startup_profile="tool_probe")
                assert timeline.count("start-enter") == 1
                assert timeline.index("recovered") < timeline.index("start-return")
                assert admission_probe["checked"]
                class RecordedTasks(set):
                    def __init__(self, tasks):
                        super().__init__(tasks)
                        self.additions = []
                    def add(self, task):
                        self.additions.append(task)
                        super().add(task)
                legacy = RecordedTasks(server.background_tasks)
                monkeypatch.setattr(server, "background_tasks", legacy)
                row = await service.submit(intent(ManualClock(), "ephemeral-project", 0, lane="durable"))
                assert row.operation_id
                assert legacy.additions == []
                assert await server.storage_backend.get_background_receipt(row.operation_id) is not None
                health = server.get_background_job_service_health()
                assert health.accepting and health.state == "running"
                await asyncio.wait_for(server._shutdown(), 3)
                assert timeline.index("stop-return") < timeline.index("backend-close")
                count = len(timeline)
                await server._shutdown()
                assert len(timeline) == count
                assert all(task in baseline or task.done() for task in asyncio.all_tasks())
            finally:
                await asyncio.wait_for(server._shutdown(), 3)

    @pytest.mark.asyncio
    async def test_legacy_task_helper_preserves_result_and_drains(self):
        server = required("scribe_mcp.server", "schedule_background_task", "drain_background_tasks")
        gate = CausalGate()
        async def chore():
            await gate.hold()
            return "legacy-result"
        task = server.schedule_background_task(chore(), service_name="test-agent", description="ephemeral")
        try:
            await asyncio.wait_for(gate.entered.wait(), 3)
            gate.release.set()
            assert await task_result(task) == "legacy-result"
            assert await server.drain_background_tasks(timeout=1) == []
        finally:
            gate.release.set()
            await clean_tasks([task])

    @pytest.mark.asyncio
    async def test_shutdown_checkpoint_is_recoverable_and_no_task_leaks(self, tmp_path):
        lifecycle_contract()
        baseline = set(asyncio.all_tasks())
        async with queue_world(tmp_path, stage="service") as (clock, backend, store, scheduling, bound):
            gate, draining = CausalGate(), asyncio.Event()
            class Events(list):
                def append(self, event):
                    super().append(event)
                    if (event.kind, event.outcome) == ("lifecycle", "draining"):
                        draining.set()
            events = Events()
            async def handler(row, probe):
                probe.mark_commit_started()
                await gate.hold()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="effect")
            service = make_service(store, handler, clock, events)
            await service.start()
            await service.start()
            receipt = await service.submit(intent(clock, "A", 0))
            try:
                await asyncio.wait_for(gate.entered.wait(), 3)
                old_claim = await store.get(receipt.operation_id)
                assert old_claim.state == "leased"
                stopping = asyncio.create_task(service.stop(admission_close=True, drain_deadline_ms=10))
                await asyncio.wait_for(draining.wait(), 3)
                assert (await service.health_snapshot()).accepting is False
                clock.advance(11)
                shutdown = await task_result(stopping)
                assert shutdown.admission_closed and shutdown.workers_stopped == 2
                assert shutdown.deadline_exceeded
                durable = await store.get(receipt.operation_id)
                assert durable is not None
                assert durable.state in {"accepted", "ready", "leased", "retry_wait"}
                assert shutdown.remaining_recoverable >= 1
                assert_emission(events, "shutdown", "admitted", [0])
                assert_emission(events, "shutdown", "deadline_exceeded", [1])
                for field in ("drained", "checkpointed", "cancelled_retryable", "remaining_recoverable", "workers_stopped"):
                    assert_emission(events, "shutdown", field, [getattr(shutdown, field)])
                before_events = len(events)
                second = await service.stop()
                assert second.admission_closed
                assert len(events) == before_events
                assert all(t in baseline or t.done() for t in asyncio.all_tasks())
            finally:
                gate.release.set()
                await service.stop()
        # The first lifecycle has exited: its SQLite pool is closed. Reopen the
        # same file, with new store/service objects and no old worker tasks.
        clock.advance(1001)
        effects, completed, recovered_events = [], asyncio.Event(), EmittedEvents()
        async with canonical_sqlite_lifecycle(tmp_path / "queue.db") as fresh_backend:
            store_type = required("scribe_mcp.background.store", "BackgroundReceiptStoreV1")
            fresh_store = store_type.BackgroundReceiptStoreV1(fresh_backend, clock=lambda: now(clock))
            assert fresh_backend is not backend and fresh_store is not store
            async def replacement_handler(row, probe):
                probe.mark_commit_started()
                effects.append((row.operation_id, row.canonical_project_key, row.payload_digest))
                completed.set()
                return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="fresh-effect")
            replacement_service = make_service(fresh_store, replacement_handler, clock, recovered_events, workers=1)
            await replacement_service.start()
            try:
                await asyncio.wait_for(completed.wait(), 3)
                await recovered_events.wait("run_time", "succeeded")
                final = await fresh_store.get(receipt.operation_id)
                assert final.state == "succeeded" and final.fencing_token > old_claim.fencing_token
                assert (await fresh_store.recover(now(clock))).pending_items == 0
                assert (await fresh_store.recover(now(clock))).pending_bytes == 0
                reconcile_receipt_effects([final], effects)
                assert_emission(recovered_events, "recovery", "recovered", [1])
                models = required("scribe_mcp.background.models", "BackgroundStaleFenceError", "BackgroundTransitionOutcomeV1")
                with pytest.raises(models.BackgroundStaleFenceError):
                    await fresh_store.transition(old_claim.operation_id, old_claim.state_version,
                        old_claim.fencing_token, models.BackgroundTransitionOutcomeV1("succeeded", result_ref="late-old"))
                assert await fresh_store.get(final.operation_id) == final
                assert len(effects) == 1
            finally:
                await replacement_service.stop()
        assert all(task in baseline or task.done() for task in asyncio.all_tasks())


# Original CORE-VAL.2 final selectors. They compose the same stage scenarios;
# stage tests are the upstream producer gates, these remain final acceptance.
@pytest.mark.asyncio
async def test_admission_is_atomically_bounded_by_items_and_bytes(tmp_path):
    await TestSBRService().test_32_admissions_last_item_and_byte_slot_are_atomic(tmp_path, 7, 448)


@pytest.mark.asyncio
async def test_duplicate_conflict_busy_and_shutdown_outcomes_are_exact(tmp_path):
    await TestSBRService().test_duplicate_conflict_busy_shutdown_and_status_cas(tmp_path)


@pytest.mark.asyncio
async def test_partition_fairness_caps_and_control_reserve(tmp_path):
    await TestSBRScheduler().test_equal_project_progress_with_control_reserve(tmp_path)


@pytest.mark.parametrize("blocked", ["running", "retry_wait", "failed_terminal", "cancelled", "draining"])
@pytest.mark.asyncio
async def test_blocked_project_does_not_head_of_line_block_peers(tmp_path, blocked):
    worker_contract()
    async with queue_world(tmp_path, stage="worker") as (clock, backend, store, scheduling, bound):
        gate, caller_gate, effects = CausalGate(), CausalGate(), []
        async def handler(row, probe):
            if row.canonical_project_key == "A":
                await gate.hold()
                kind = "transient_failure" if blocked == "retry_wait" else (
                    "permanent_failure" if blocked == "failed_terminal" else "succeeded")
                return worker_contract().BackgroundExecutionOutcomeV1(kind,
                    result_ref="A" if kind == "succeeded" else None,
                    error_code="FAULT" if kind != "succeeded" else None)
            effects.append(row.canonical_project_key)
            return worker_contract().BackgroundExecutionOutcomeV1("succeeded", result_ref="peer")
        for n in range(31):
            await ready(store, intent(clock, "A", n, size=16384), bound)
        a_worker = make_worker("A-held", scheduling, store, handler, clock)
        async def blocked_caller():
            step = await a_worker.run_once()
            await caller_gate.hold()
            return step
        task = asyncio.create_task(blocked_caller())
        try:
            await asyncio.wait_for(gate.entered.wait(), 3)
            await ready(store, intent(clock, "B", 0), bound)
            await ready(store, intent(clock, "C", 0), bound)
            if blocked == "cancelled":
                a_worker.request_cancel("A:heavy:0")
            if blocked == "draining":
                a_worker.stop_claiming()
            if blocked in {"retry_wait", "failed_terminal", "cancelled"}:
                gate.release.set()
                await asyncio.wait_for(caller_gate.entered.wait(), 3)
                assert (await store.get("A:heavy:0")).state == blocked
            else:
                assert (await store.get("A:heavy:0")).state == "leased"
            peer_worker = make_worker("peer", scheduling, store, handler, clock)
            for _ in range(3):
                await asyncio.wait_for(peer_worker.run_once(), 3)
                if set(effects) == {"B", "C"}:
                    break
            assert set(effects) == {"B", "C"}
            assert not caller_gate.release.is_set()
            if blocked in {"running", "draining"}:
                assert not gate.release.is_set()
        finally:
            gate.release.set()
            caller_gate.release.set()
            await clean_tasks([task])


@pytest.mark.asyncio
async def test_retry_worker_death_and_stale_fence_are_deterministic(tmp_path):
    await TestSBRWorker().test_worker_death_reclaim_rejects_late_completion(tmp_path)


@pytest.mark.parametrize("commit_started", [False, True])
@pytest.mark.asyncio
async def test_cancellation_races_have_closed_cardinality_clean_outcomes(tmp_path, commit_started):
    await TestSBRWorker().test_leased_cancellation_respects_commit_barrier(tmp_path, commit_started)


@pytest.mark.asyncio
async def test_shutdown_checkpoints_recovers_and_leaks_no_tasks(tmp_path):
    await TestSBRLifecycle().test_shutdown_checkpoint_is_recoverable_and_no_task_leaks(tmp_path)


@pytest.mark.asyncio
async def test_background_metrics_are_exact_and_bounded_cardinality(tmp_path):
    await TestSBRService().test_foreground_ack_status_cancel_budget_and_event_counts(tmp_path)
