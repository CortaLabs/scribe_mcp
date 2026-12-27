"""Deterministic, host-neutral scheduling over durable background receipts."""

from __future__ import annotations

import asyncio
import math
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from scribe_mcp.background.models import (
    BackgroundLane,
    BackgroundPartitionV1,
    BackgroundRecoverySnapshotV1,
    DurableOperationReceiptV1,
)
from scribe_mcp.background.store import BackgroundReceiptStoreV1


_LANES: tuple[BackgroundLane, ...] = ("control", "durable", "heavy")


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
    """Bounded snapshot of durable queue and scheduler service counters."""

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


class BackgroundSchedulerV1:
    """Choose eligible receipts with lane DRR and canonical-project DRR."""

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
        self._lane_deficits: dict[BackgroundLane, int] = {}
        self._lane_cursor: BackgroundLane | None = None
        self._project_deficits: dict[tuple[BackgroundLane, str], int] = {}
        self._project_cursors: dict[BackgroundLane, str | None] = {}
        self._eligible_since: dict[str, datetime] = {}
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
        self._has_recovered = False

    def _now(self) -> datetime:
        now = self._clock()
        _aware_datetime("clock result", now)
        return now

    async def recover(self) -> BackgroundRecoverySnapshotV1:
        """Rebuild eligibility and reset ephemeral DRR state from C-08 truth."""
        async with self._lock:
            now = self._now()
            snapshot = await self._store.recover(now)
            self._lane_deficits.clear()
            self._project_deficits.clear()
            self._lane_cursor = None
            self._project_cursors.clear()
            eligible = self._eligible_partitions(snapshot, now)
            lanes = [lane for lane in _LANES if any(key[0] == lane for key in eligible)]
            self._lane_cursor = lanes[0] if lanes else None
            for lane in lanes:
                projects = sorted(project for candidate_lane, project in eligible if candidate_lane == lane)
                self._project_cursors[lane] = projects[0] if projects else None
            self._has_recovered = True
            self._update_metrics(snapshot, now, {project for _, project in eligible})
            return snapshot

    async def claim_next(self, worker_id: str, *, lease_ms: int) -> DurableOperationReceiptV1 | None:
        """Claim the next eligible partition through the C-08 store facade."""
        if not isinstance(worker_id, str) or not worker_id:
            raise ValueError("worker_id must be a non-empty string")
        _positive_integer("lease_ms", lease_ms)
        async with self._lock:
            now = self._now()
            snapshot = await self._store.recover(now)
            candidates = self._eligible_partitions(snapshot, now)
            if not self._has_recovered:
                self._seed_cursors(candidates)
                self._has_recovered = True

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
                lane, project_key, _expected_cost = choice
                receipt = await self._store.claim(
                    BackgroundPartitionV1(project_key, lane), worker_id, lease_ms
                )
                if receipt is None:
                    self._restore_scheduler_state(state_before_choice)
                    excluded.add((lane, project_key))
                    continue

                actual_cost = self._job_cost(receipt.payload_bytes)
                self._lane_deficits[lane] = self._lane_deficits.get(lane, 0) - actual_cost
                project_partition = (lane, project_key)
                self._project_deficits[project_partition] = (
                    self._project_deficits.get(project_partition, 0) - actual_cost
                )
                remaining = {
                    partition: [row for row in rows if row.operation_id != receipt.operation_id]
                    for partition, rows in eligible.items()
                }
                remaining = {partition: rows for partition, rows in remaining.items() if rows}
                self._advance_after_claim(lane, project_key, remaining)
                self._project_starts[project_key] += 1
                if (
                    worker_id not in self._worker_claims
                    and len(self._worker_claims) >= self._config.global_concurrency
                ):
                    self._worker_claims.pop(next(iter(self._worker_claims)))
                self._worker_claims[worker_id] += 1
                after_now = self._now()
                after = await self._store.recover(after_now)
                current_eligible = self._capacity_eligible(
                    self._eligible_partitions(after, after_now), after
                )
                self._eligible_since[project_key] = after_now
                self._starved_projects.discard(project_key)
                self._update_metrics(after, after_now, {project for _, project in current_eligible})
                return receipt

            self._update_metrics(snapshot, now, {project for _, project in self._capacity_eligible(candidates, snapshot)})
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

    def _seed_cursors(self, partitions) -> None:
        eligible = set(partitions)
        lanes = [lane for lane in _LANES if any(candidate_lane == lane for candidate_lane, _ in eligible)]
        self._lane_cursor = self._lane_cursor if self._lane_cursor in lanes else (lanes[0] if lanes else None)
        for lane in _LANES:
            projects = sorted(project for candidate_lane, project in eligible if candidate_lane == lane)
            self._project_cursors[lane] = (
                self._project_cursors.get(lane)
                if self._project_cursors.get(lane) in projects
                else (projects[0] if projects else None)
            )
        self._project_deficits = {
            key: value for key, value in self._project_deficits.items() if key in eligible
        }

    def _eligible_partitions(
        self,
        snapshot: BackgroundRecoverySnapshotV1,
        now: datetime,
    ) -> dict[tuple[BackgroundLane, str], list[DurableOperationReceiptV1]]:
        reclaimable = set(snapshot.reclaimable_operation_ids)
        active_by_project: Counter[str] = Counter(
            receipt.canonical_project_key
            for receipt in snapshot.receipts
            if receipt.state == "leased" and receipt.operation_id not in reclaimable
        )
        eligible: dict[tuple[BackgroundLane, str], list[DurableOperationReceiptV1]] = defaultdict(list)
        for receipt in snapshot.receipts:
            is_ready = receipt.state == "ready"
            is_due_retry = receipt.state == "retry_wait" and receipt.next_attempt_at <= now
            is_expired_lease = receipt.state == "leased" and receipt.operation_id in reclaimable
            if not (is_ready or is_due_retry or is_expired_lease):
                continue
            if active_by_project[receipt.canonical_project_key] >= self._config.max_project_concurrency:
                continue
            eligible[(receipt.lane, receipt.canonical_project_key)].append(receipt)
        for rows in eligible.values():
            rows.sort(key=lambda row: (row.created_at, row.operation_id))
        return dict(eligible)

    def _capacity_eligible(self, candidates, snapshot):
        reclaimable = set(snapshot.reclaimable_operation_ids)
        active = [
            receipt
            for receipt in snapshot.receipts
            if receipt.state == "leased" and receipt.operation_id not in reclaimable
        ]
        if len(active) >= self._config.global_concurrency:
            return {}
        active_by_lane = Counter(receipt.lane for receipt in active)
        eligible_lanes = {lane for lane, _ in candidates}
        result = {}
        heavy_limit = max(
            0,
            self._config.global_concurrency
            - self._config.control_reserved_slots
            - self._config.durable_reserved_slots,
        )
        for partition, rows in candidates.items():
            lane, _ = partition
            if lane == "heavy" and active_by_lane["heavy"] >= heavy_limit:
                continue
            if lane == "durable" and active_by_lane["durable"] >= (
                self._config.global_concurrency - self._config.control_reserved_slots
            ):
                continue
            if lane != "control" and "control" in eligible_lanes:
                control_needed = max(0, self._config.control_reserved_slots - active_by_lane["control"])
                if len(active) + 1 + control_needed > self._config.global_concurrency:
                    continue
            result[partition] = rows
        return result

    def _job_cost(self, payload_bytes: int) -> int:
        return max(1, (payload_bytes + self._config.payload_quantum_bytes - 1) // self._config.payload_quantum_bytes)

    def _lane_quantum(self, lane: BackgroundLane) -> int:
        return getattr(self._config, f"{lane}_quantum")

    def _project_weight(self, project_key: str) -> int:
        return dict(self._config.project_weights).get(project_key, 1)

    def _choose(self, candidates):
        lanes = [lane for lane in _LANES if any(candidate_lane == lane for candidate_lane, _ in candidates)]
        if not lanes:
            return None
        self._seed_cursors(candidates.keys())
        lane_order = self._cycle_from(lanes, self._lane_cursor)
        candidate_by_lane = {}

        for lane in lane_order:
            project_choice = self._peek_project(lane, candidates)
            if project_choice is None:
                self._advance_lane(lane, lanes)
                continue
            project_key, cost, project_state = project_choice
            deficit = self._lane_deficits.get(lane, 0)
            if deficit < cost:
                deficit += self._lane_quantum(lane)
                self._lane_deficits[lane] = deficit
            if deficit >= cost:
                self._project_deficits.update(project_state[0])
                self._project_cursors.update(project_state[1])
                self._lane_cursor = lane
                return lane, project_key, cost
            candidate_by_lane[lane] = (project_key, cost, project_state)
            self._advance_lane(lane, lanes)

        # All visited lanes received one quantum. Jump the minimum complete
        # number of DRR rounds needed for any candidate to become serviceable.
        if not candidate_by_lane:
            return None
        rounds = min(
            max(1, math.ceil((cost - self._lane_deficits.get(lane, 0)) / self._lane_quantum(lane)))
            for lane, (_, cost, _) in candidate_by_lane.items()
        )
        for lane in candidate_by_lane:
            self._lane_deficits[lane] += (rounds - 1) * self._lane_quantum(lane)
        for lane in self._cycle_from(lanes, self._lane_cursor):
            if lane not in candidate_by_lane:
                continue
            project_key, cost, project_state = candidate_by_lane[lane]
            if self._lane_deficits[lane] < cost:
                self._lane_deficits[lane] += self._lane_quantum(lane)
            if self._lane_deficits[lane] >= cost:
                self._project_deficits.update(project_state[0])
                self._project_cursors.update(project_state[1])
                self._lane_cursor = lane
                return lane, project_key, cost
            self._advance_lane(lane, lanes)
        return None

    def _peek_project(self, lane, candidates):
        projects = sorted(project for candidate_lane, project in candidates if candidate_lane == lane)
        if not projects:
            return None
        cursor = self._project_cursors.get(lane)
        if cursor not in projects:
            cursor = projects[0]
        deficits = dict(self._project_deficits)
        cursors = dict(self._project_cursors)
        cursors[lane] = cursor
        candidates_by_project = {
            project: candidates[(lane, project)][0]
            for project in projects
        }
        weights = {project: self._project_weight(project) for project in projects}

        for project in self._cycle_from(projects, cursor):
            cost = self._job_cost(candidates_by_project[project].payload_bytes)
            key = (lane, project)
            deficit = deficits.get(key, 0)
            if deficit < cost:
                deficit += weights[project]
            deficits[key] = deficit
            if deficit >= cost:
                cursors[lane] = project
                return project, cost, (deficits, cursors)
            cursors[lane] = self._next(project, projects)

        rounds = min(
            max(1, math.ceil((self._job_cost(candidates_by_project[project].payload_bytes)
                              - deficits.get((lane, project), 0)) / weights[project]))
            for project in projects
        )
        for project in projects:
            deficits[(lane, project)] = deficits.get((lane, project), 0) + (rounds - 1) * weights[project]
        for project in self._cycle_from(projects, cursor):
            cost = self._job_cost(candidates_by_project[project].payload_bytes)
            key = (lane, project)
            if deficits[key] < cost:
                deficits[key] += weights[project]
            if deficits[key] >= cost:
                cursors[lane] = project
                return project, cost, (deficits, cursors)
            cursors[lane] = self._next(project, projects)
        return None

    def _advance_after_claim(self, lane, project_key, candidates) -> None:
        projects = sorted(project for candidate_lane, project in candidates if candidate_lane == lane)
        if project_key in projects:
            next_rows = candidates.get((lane, project_key), ())
            next_cost = self._job_cost(next_rows[0].payload_bytes) if next_rows else None
            key = (lane, project_key)
            if next_cost is not None and self._project_deficits.get(key, 0) >= next_cost:
                self._project_cursors[lane] = project_key
            else:
                self._project_cursors[lane] = self._next(project_key, projects)
        else:
            self._project_cursors[lane] = projects[0] if projects else None
        lane_rows = [
            row for (candidate_lane, _), rows in candidates.items() if candidate_lane == lane for row in rows
        ]
        lane_next_cost = min((self._job_cost(row.payload_bytes) for row in lane_rows), default=None)
        if lane_next_cost is not None and self._lane_deficits.get(lane, 0) >= lane_next_cost:
            self._lane_cursor = lane
        else:
            lanes = [candidate_lane for candidate_lane in _LANES if any(k[0] == candidate_lane for k in candidates)]
            self._advance_lane(lane, lanes)

    def _update_metrics(self, snapshot, now, eligible_projects) -> None:
        active_ids = set(snapshot.reclaimable_operation_ids)
        active = [
            receipt
            for receipt in snapshot.receipts
            if receipt.state == "leased" and receipt.operation_id not in active_ids
        ]
        self._ready = sum(receipt.state == "ready" for receipt in snapshot.receipts)
        self._retry_wait = sum(receipt.state == "retry_wait" for receipt in snapshot.receipts)
        self._leased = sum(receipt.state == "leased" for receipt in snapshot.receipts)
        self._pending_items = snapshot.pending_items
        self._pending_bytes = snapshot.pending_bytes
        self._item_high_water = max(self._item_high_water, snapshot.pending_items)
        self._byte_high_water = max(self._byte_high_water, snapshot.pending_bytes)
        self._concurrency_high_water = max(self._concurrency_high_water, len(active))

        active_projects = {receipt.canonical_project_key for receipt in snapshot.receipts}
        self._project_starts = Counter(
            {project: count for project, count in self._project_starts.items() if project in active_projects}
        )
        for project in active_projects:
            if project not in self._eligible_since:
                self._eligible_since[project] = now
        for project in tuple(self._eligible_since):
            if project not in eligible_projects:
                self._eligible_since.pop(project, None)
                self._starved_projects.discard(project)
        for project in eligible_projects:
            since = self._eligible_since.setdefault(project, now)
            if now - since >= timedelta(seconds=5) and project not in self._starved_projects:
                self._starved_projects.add(project)
                self._starvation_windows_ge_5s += 1

    @staticmethod
    def _next(value, values):
        return values[(values.index(value) + 1) % len(values)]

    @classmethod
    def _cycle_from(cls, values, first):
        if not values:
            return ()
        start = first if first in values else values[0]
        index = values.index(start)
        return tuple(values[index:] + values[:index])

    def _advance_lane(self, lane, lanes):
        if lanes:
            self._lane_cursor = self._next(lane, lanes) if lane in lanes else lanes[0]

    def _scheduler_state(self):
        return (
            dict(self._lane_deficits),
            self._lane_cursor,
            dict(self._project_deficits),
            dict(self._project_cursors),
        )

    def _restore_scheduler_state(self, state) -> None:
        self._lane_deficits, self._lane_cursor, self._project_deficits, self._project_cursors = state
