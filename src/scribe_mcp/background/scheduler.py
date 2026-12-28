"""Deterministic, host-neutral scheduling over durable background receipts."""

from __future__ import annotations

import asyncio
import math
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from scribe_mcp.background.models import (
    BackgroundLane,
    BackgroundPartitionV1,
    BackgroundRecoverySnapshotV1,
    DurableOperationReceiptV1,
)
from scribe_mcp.background.store import BackgroundReceiptStoreV1


def _positive_integer(name: str, value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _nonnegative_integer(name: str, value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _aware_datetime(name: str, value: datetime) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")


@dataclass(frozen=True)
class BackgroundSchedulerConfigV1:
    """Immutable concurrency, reserve, and DRR quantum configuration."""

    global_concurrency: int
    max_project_concurrency: int
    control_reserved_slots: int
    durable_reserved_slots: int
    control_quantum: int = 1
    durable_quantum: int = 1
    heavy_quantum: int = 1
    payload_quantum_bytes: int = 65536
    project_weights: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        _positive_integer("global_concurrency", self.global_concurrency)
        _positive_integer("max_project_concurrency", self.max_project_concurrency)
        _nonnegative_integer("control_reserved_slots", self.control_reserved_slots)
        _nonnegative_integer("durable_reserved_slots", self.durable_reserved_slots)
        for name in ("control_quantum", "durable_quantum", "heavy_quantum", "payload_quantum_bytes"):
            _positive_integer(name, getattr(self, name))
        if self.control_reserved_slots + self.durable_reserved_slots > self.global_concurrency:
            raise ValueError("reserved slots cannot exceed global_concurrency")

        if not isinstance(self.project_weights, tuple):
            raise ValueError("project_weights must be a tuple of (canonical_project_key, weight) pairs")
        normalized: list[tuple[str, int]] = []
        seen: set[str] = set()
        for pair in self.project_weights:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("project_weights entries must be two-item tuples")
            project_key, weight = pair
            if not isinstance(project_key, str) or not project_key.strip():
                raise ValueError("project weight keys must be non-blank canonical project keys")
            if project_key in seen:
                raise ValueError("project weight keys must be unique")
            _positive_integer("project weight", weight)
            seen.add(project_key)
            normalized.append((project_key, weight))
        object.__setattr__(self, "project_weights", tuple(sorted(normalized)))


@dataclass(frozen=True)
class BackgroundSchedulerMetricsV1:
    """Bounded snapshot of durable queue and scheduler service counters.

    Gauges are as of the last claim or recovery. ``starvation_windows_ge_5s``
    measures waits, not blame, plain saturation included: it counts a project
    once when it has waited five seconds or more with claimable work below its
    cap. A counted wait really happened; a wait may be longer than counted,
    never shorter. Ready times come from the store's receipts.
    """

    ready: int
    retry_wait: int
    leased: int
    pending_items: int
    pending_bytes: int
    item_high_water: int
    byte_high_water: int
    concurrency_high_water: int
    starvation_windows_ge_5s: int
    project_service_starts: tuple[tuple[str, int], ...]
    worker_claims: tuple[tuple[str, int], ...]


@dataclass
class _Turns:
    """Order, credit and open turns of one level: the lanes, or one lane's projects."""

    order: list[str] = field(default_factory=list)
    credit: dict[str, int] = field(default_factory=dict)
    allowance: dict[str, int] = field(default_factory=dict)

    def copy(self) -> _Turns:
        return _Turns(list(self.order), dict(self.credit), dict(self.allowance))

    def retain(self, present: set[str]) -> None:
        """Entries without work lose everything; new ones join at the back."""
        kept = [key for key in self.order if key in present]
        self.order = kept + sorted(present.difference(kept))
        self.credit = {key: self.credit.get(key, 0) for key in self.order}
        self.allowance = {key: value for key, value in self.allowance.items() if key in present}

    def choose(self, costs: dict[str, int], quantum: Callable[[str], int]) -> str:
        """Return the entry to serve from those in ``costs``; all others are untouched."""
        for _ in range(2):
            for key in [key for key in self.order if key in costs]:
                if key not in self.allowance:
                    self.credit[key] += quantum(key)
                    self.allowance[key] = quantum(key)
                if self.credit[key] >= costs[key]:
                    return key
                self._close(key)
            # Nobody could pay: add the whole rounds in which still nobody could.
            rounds = min(math.ceil((cost - self.credit[key]) / quantum(key)) for key, cost in costs.items())
            for key in costs:
                self.credit[key] += (rounds - 1) * quantum(key)
        raise AssertionError("an eligible entry is served within one round")

    def charge(self, key: str, cost: int) -> None:
        self.credit[key] -= cost
        self.allowance[key] -= cost
        if self.allowance[key] <= 0:
            self._close(key)

    def _close(self, key: str) -> None:
        del self.allowance[key]
        self.order.remove(key)
        self.order.append(key)


class BackgroundSchedulerV1:
    """Choose eligible receipts with lane DRR and canonical-project DRR.

    Lanes, and the projects within a lane, take turns by one rule. A turn adds
    the entry's quantum to its credit and may spend that much; an entry that is
    blocked keeps its place, credit and open turn. Caps hold per scheduler
    instance, so use one instance per store.

    Known limit: a lane's credit is shared by its projects. A project with large
    jobs whose own cap blocks it at every decision at which the lane could pay
    can wait without end.
    """

    def __init__(
        self,
        store: BackgroundReceiptStoreV1,
        config: BackgroundSchedulerConfigV1,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._store = store
        self._config = config
        self._clock = clock
        self._lock = asyncio.Lock()
        self._lane_turns = _Turns()
        self._project_turns: dict[BackgroundLane, _Turns] = {}
        # Starvation: no wait is dated before the floor, a project's last service
        # or the last decision that saw it at its cap or just after.
        self._floor = self._now()
        self._floors: dict[str, datetime] = {}
        self._capped: set[str] = set()
        self._starved_projects: set[str] = set()
        self._project_starts: Counter[str] = Counter()
        self._worker_claims: Counter[str] = Counter()
        self._ready = 0
        self._retry_wait = 0
        self._leased = 0
        self._pending_items = 0
        self._pending_bytes = 0
        self._item_high_water = 0
        self._byte_high_water = 0
        self._concurrency_high_water = 0
        self._starvation_windows_ge_5s = 0

    def _now(self) -> datetime:
        now = self._clock()
        _aware_datetime("clock result", now)
        return now

    async def recover(self) -> BackgroundRecoverySnapshotV1:
        """Rebuild eligibility and reset ephemeral DRR state from C-08 truth."""
        async with self._lock:
            now = self._now()
            snapshot = await self._store.recover(now)
            self._lane_turns = _Turns()
            self._project_turns = {}
            self._floor = now
            self._floors = {}
            self._capped = set()
            self._starved_projects = set()
            self._update_metrics(snapshot, now)
            return snapshot

    async def claim_next(self, worker_id: str, *, lease_ms: int) -> DurableOperationReceiptV1 | None:
        """Claim the next eligible partition through the C-08 store facade.

        Turns are restored when the store's claim raises or returns nothing. Treat
        any exception as possibly having leased a row: a clock or recovery
        failure (or cancellation) after a successful claim loses the receipt
        until its lease expires.
        """
        if not isinstance(worker_id, str) or not worker_id:
            raise ValueError("worker_id must be a non-empty string")
        _positive_integer("lease_ms", lease_ms)
        async with self._lock:
            now = self._now()
            snapshot = await self._store.recover(now)
            claimable = self._claimable_partitions(snapshot, now)
            self._retain_turns(claimable)
            candidates = self._uncapped_partitions(claimable, snapshot)
            # Before the claim, so that a wait ending in service is still measured.
            self._observe_waits(snapshot, claimable, now)

            excluded: set[tuple[BackgroundLane, str]] = set()
            attempts = len(candidates)
            for _ in range(attempts):
                eligible = {partition: rows for partition, rows in candidates.items() if partition not in excluded}
                eligible = self._capacity_eligible(eligible, snapshot)
                if not eligible:
                    break
                state_before_choice = self._scheduler_state()
                choice = self._choose(eligible)
                if choice is None:
                    break
                lane, project_key = choice
                try:
                    receipt = await self._store.claim(
                        BackgroundPartitionV1(project_key, lane), worker_id, lease_ms
                    )
                except BaseException:
                    self._restore_scheduler_state(state_before_choice)
                    # The claim may have leased: date the next wait from the next observation.
                    self._capped.add(project_key)
                    raise
                if receipt is None:
                    self._restore_scheduler_state(state_before_choice)
                    excluded.add((lane, project_key))
                    continue

                cost = self._job_cost(receipt.payload_bytes)
                self._lane_turns.charge(lane, cost)
                self._project_turns[lane].charge(project_key, cost)
                self._project_starts[project_key] += 1
                if (
                    worker_id not in self._worker_claims
                    and len(self._worker_claims) >= self._config.global_concurrency
                ):
                    self._worker_claims.pop(next(iter(self._worker_claims)))
                self._worker_claims[worker_id] += 1
                # Recorded from this snapshot, so a failing read below cannot lose it.
                self._floors[project_key] = now
                self._starved_projects.discard(project_key)
                running = sum(
                    lease.canonical_project_key == project_key for lease in self._active_leases(snapshot)
                )
                if running + 1 >= self._config.max_project_concurrency:
                    self._capped.add(project_key)
                after_now = self._now()
                # The service ends here; ``now`` above stands only if the clock failed.
                self._floors[project_key] = after_now
                self._update_metrics(await self._store.recover(after_now), after_now)
                return receipt

            self._update_metrics(snapshot, now)
            return None

    def metrics_snapshot(self) -> BackgroundSchedulerMetricsV1:
        """Return the latest durable counts and bounded scheduler counters."""
        return BackgroundSchedulerMetricsV1(
            ready=self._ready,
            retry_wait=self._retry_wait,
            leased=self._leased,
            pending_items=self._pending_items,
            pending_bytes=self._pending_bytes,
            item_high_water=self._item_high_water,
            byte_high_water=self._byte_high_water,
            concurrency_high_water=self._concurrency_high_water,
            starvation_windows_ge_5s=self._starvation_windows_ge_5s,
            project_service_starts=tuple(sorted(self._project_starts.items())),
            worker_claims=tuple(sorted(self._worker_claims.items())),
        )

    def _retain_turns(self, claimable) -> None:
        lanes = {lane for lane, _ in claimable}
        self._lane_turns.retain(lanes)
        self._project_turns = {lane: self._project_turns.get(lane, _Turns()) for lane in lanes}
        for lane, turns in self._project_turns.items():
            turns.retain({project for candidate_lane, project in claimable if candidate_lane == lane})

    @staticmethod
    def _active_leases(snapshot):
        reclaimable = set(snapshot.reclaimable_operation_ids)
        return [
            receipt
            for receipt in snapshot.receipts
            if receipt.state == "leased" and receipt.operation_id not in reclaimable
        ]

    def _claimable_partitions(
        self,
        snapshot: BackgroundRecoverySnapshotV1,
        now: datetime,
    ) -> dict[tuple[BackgroundLane, str], list[DurableOperationReceiptV1]]:
        reclaimable = set(snapshot.reclaimable_operation_ids)
        claimable: dict[tuple[BackgroundLane, str], list[DurableOperationReceiptV1]] = defaultdict(list)
        for receipt in snapshot.receipts:
            is_ready = receipt.state == "ready"
            is_due_retry = receipt.state == "retry_wait" and receipt.next_attempt_at <= now
            is_expired_lease = receipt.state == "leased" and receipt.operation_id in reclaimable
            if not (is_ready or is_due_retry or is_expired_lease):
                continue
            claimable[(receipt.lane, receipt.canonical_project_key)].append(receipt)
        for rows in claimable.values():
            rows.sort(key=lambda row: (row.created_at, row.operation_id))
        return dict(claimable)

    def _uncapped_partitions(self, claimable, snapshot):
        """Return the claimable partitions whose project is below its concurrency cap."""
        active_by_project: Counter[str] = Counter(
            receipt.canonical_project_key for receipt in self._active_leases(snapshot)
        )
        return {
            partition: rows
            for partition, rows in claimable.items()
            if active_by_project[partition[1]] < self._config.max_project_concurrency
        }

    def _capacity_eligible(self, candidates, snapshot):
        active = self._active_leases(snapshot)
        free = self._config.global_concurrency - len(active)
        if free <= 0:
            return {}
        active_by_lane = Counter(receipt.lane for receipt in active)
        shared = self._config.global_concurrency - self._config.control_reserved_slots
        # Durable and heavy share what the control reserve leaves, queued control or not.
        shared_full = active_by_lane["durable"] + active_by_lane["heavy"] >= shared
        heavy_full = active_by_lane["heavy"] >= max(0, shared - self._config.durable_reserved_slots)
        # No other lane may take a slot that waiting durable work has reserved.
        reserve_held = any(lane == "durable" for lane, _ in candidates) and (
            free - 1 < self._config.durable_reserved_slots - active_by_lane["durable"]
        )
        blocked = {
            "control": reserve_held,
            "durable": shared_full,
            "heavy": shared_full or heavy_full or reserve_held,
        }
        return {partition: rows for partition, rows in candidates.items() if not blocked[partition[0]]}

    def _job_cost(self, payload_bytes: int) -> int:
        return max(1, (payload_bytes + self._config.payload_quantum_bytes - 1) // self._config.payload_quantum_bytes)

    def _lane_quantum(self, lane: BackgroundLane) -> int:
        return getattr(self._config, f"{lane}_quantum")

    def _project_weight(self, project_key: str) -> int:
        return dict(self._config.project_weights).get(project_key, 1)

    def _choose(self, candidates):
        """Pick a lane and project; only the chosen lane's project turns change."""
        if not candidates:
            return None
        trials = {}
        for lane in {candidate_lane for candidate_lane, _ in candidates}:
            costs = {
                project: self._job_cost(rows[0].payload_bytes)
                for (candidate_lane, project), rows in candidates.items()
                if candidate_lane == lane
            }
            turns = self._project_turns[lane].copy()
            project = turns.choose(costs, self._project_weight)
            trials[lane] = (project, costs[project], turns)
        lane = self._lane_turns.choose({lane: trial[1] for lane, trial in trials.items()}, self._lane_quantum)
        project, _, self._project_turns[lane] = trials[lane]
        return lane, project

    def _update_metrics(self, snapshot, now) -> None:
        self._ready = sum(receipt.state == "ready" for receipt in snapshot.receipts)
        self._retry_wait = sum(receipt.state == "retry_wait" for receipt in snapshot.receipts)
        self._leased = sum(receipt.state == "leased" for receipt in snapshot.receipts)
        self._pending_items = snapshot.pending_items
        self._pending_bytes = snapshot.pending_bytes
        self._item_high_water = max(self._item_high_water, snapshot.pending_items)
        self._byte_high_water = max(self._byte_high_water, snapshot.pending_bytes)
        self._concurrency_high_water = max(
            self._concurrency_high_water, len(self._active_leases(snapshot))
        )

        known = {receipt.canonical_project_key for receipt in snapshot.receipts}
        self._project_starts = Counter(
            {project: count for project, count in self._project_starts.items() if project in known}
        )
        self._observe_waits(snapshot, self._claimable_partitions(snapshot, now), now)

    def _observe_waits(self, snapshot, claimable, now) -> None:
        """Count each project once that has waited five seconds since it could be served."""
        active = Counter(receipt.canonical_project_key for receipt in self._active_leases(snapshot))
        capped = {
            project for project, count in active.items() if count >= self._config.max_project_concurrency
        }
        for project in capped | self._capped:
            self._floors[project] = now
        self._capped = capped

        ready: dict[str, datetime] = {}
        for (_, project), rows in claimable.items():
            earliest = min(self._ready_time(row) for row in rows)
            ready[project] = min(earliest, ready.get(project, earliest))
        self._starved_projects &= ready.keys() - capped
        for project, earliest in ready.items():
            since = max(earliest, self._floors.get(project, self._floor), self._floor)
            if now - since >= timedelta(seconds=5) and project not in self._starved_projects:
                self._starved_projects.add(project)
                self._starvation_windows_ge_5s += 1

        known = {receipt.canonical_project_key for receipt in snapshot.receipts}
        self._floors = {project: floor for project, floor in self._floors.items() if project in known}

    @staticmethod
    def _ready_time(receipt) -> datetime:
        if receipt.state == "ready":
            return receipt.updated_at
        if receipt.state == "retry_wait":
            return max(receipt.next_attempt_at, receipt.updated_at)
        return receipt.lease_expires_at

    def _scheduler_state(self):
        return (
            self._lane_turns.copy(),
            {lane: turns.copy() for lane, turns in self._project_turns.items()},
        )

    def _restore_scheduler_state(self, state) -> None:
        self._lane_turns, self._project_turns = state
