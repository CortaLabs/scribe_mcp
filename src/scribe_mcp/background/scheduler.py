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
    """Bounded snapshot of durable queue and scheduler service counters.

    Gauges are as of the last claim or recovery. ``starvation_windows_ge_5s``
    measures waits, not blame: it counts each period of five seconds or more in
    which a project had claimable work below its own cap, plain saturation
    included.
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


class BackgroundSchedulerV1:
    """Choose eligible receipts with lane DRR and canonical-project DRR.

    Each level keeps an order of turns: a served entry goes to the back once its
    credit is used, and a blocked entry keeps its place. Caps hold per scheduler
    instance, so use one instance per store.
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
        self._lane_deficits: dict[BackgroundLane, int] = {}
        self._lane_order: list[BackgroundLane] = []
        self._project_deficits: dict[tuple[BackgroundLane, str], int] = {}
        self._project_orders: dict[BackgroundLane, list[str]] = {}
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
            self._lane_order.clear()
            self._project_orders.clear()
            self._update_metrics(snapshot, now)
            return snapshot

    async def claim_next(self, worker_id: str, *, lease_ms: int) -> DurableOperationReceiptV1 | None:
        """Claim the next eligible partition through the C-08 store facade.

        Turn orders and deficits are restored when the store's claim raises. Treat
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
            self._retain_claimable(claimable)
            candidates = self._uncapped_partitions(claimable, snapshot)
            # Before the claim, so that a wait ending in service is still measured.
            self._observe_waits({project for _, project in candidates}, now)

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
                    raise
                if receipt is None:
                    self._restore_scheduler_state(state_before_choice)
                    excluded.add((lane, project_key))
                    continue

                self._charge(lane, project_key, receipt, claimable)
                self._project_starts[project_key] += 1
                if (
                    worker_id not in self._worker_claims
                    and len(self._worker_claims) >= self._config.global_concurrency
                ):
                    self._worker_claims.pop(next(iter(self._worker_claims)))
                self._worker_claims[worker_id] += 1
                self._eligible_since.pop(project_key, None)
                self._starved_projects.discard(project_key)
                after_now = self._now()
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

    def _retain_claimable(self, claimable) -> None:
        """Keep turns and credit only for claimable work, caps and capacity aside."""
        heads = {key: self._job_cost(rows[0].payload_bytes) for key, rows in claimable.items()}
        lane_heads: dict[BackgroundLane, int] = {}
        for (lane, _), cost in heads.items():
            lane_heads[lane] = max(cost, lane_heads.get(lane, 0))
        # Credit saved for a job that has since gone must not buy a long burst.
        self._lane_deficits = {
            lane: min(value, max(lane_heads[lane], self._lane_quantum(lane)))
            for lane, value in self._lane_deficits.items()
            if lane in lane_heads
        }
        self._project_deficits = {
            key: min(value, max(heads[key], self._project_weight(key[1])))
            for key, value in self._project_deficits.items()
            if key in heads
        }
        self._lane_order = self._retain_order(self._lane_order, set(lane_heads))
        self._project_orders = {
            lane: self._retain_order(
                self._project_orders.get(lane, []),
                {project for candidate_lane, project in heads if candidate_lane == lane},
            )
            for lane in lane_heads
        }

    @staticmethod
    def _retain_order(order, present):
        kept = [key for key in order if key in present]
        return kept + sorted(present.difference(kept))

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
        # Control may not take a slot that waiting durable work has reserved.
        control_full = any(lane == "durable" for lane, _ in candidates) and (
            free - 1 < self._config.durable_reserved_slots - active_by_lane["durable"]
        )
        blocked = {
            "control": control_full,
            "durable": shared_full,
            "heavy": shared_full or heavy_full,
        }
        return {partition: rows for partition, rows in candidates.items() if not blocked[partition[0]]}

    def _job_cost(self, payload_bytes: int) -> int:
        return max(1, (payload_bytes + self._config.payload_quantum_bytes - 1) // self._config.payload_quantum_bytes)

    def _lane_quantum(self, lane: BackgroundLane) -> int:
        return getattr(self._config, f"{lane}_quantum")

    def _project_weight(self, project_key: str) -> int:
        return dict(self._config.project_weights).get(project_key, 1)

    def _choose(self, candidates):
        """Pick a lane and project by DRR; only the chosen lane's project turns move."""
        if not candidates:
            return None
        choices = {}
        for lane in {candidate_lane for candidate_lane, _ in candidates}:
            costs = {
                project: self._job_cost(rows[0].payload_bytes)
                for (candidate_lane, project), rows in candidates.items()
                if candidate_lane == lane
            }
            order = list(self._project_orders[lane])
            deficits = {project: self._project_deficits.get((lane, project), 0) for project in costs}
            project = self._next_turn(order, costs, self._project_weight, deficits)
            choices[lane] = (project, costs[project], order, deficits)
        lane = self._next_turn(
            self._lane_order,
            {lane: choice[1] for lane, choice in choices.items()},
            self._lane_quantum,
            self._lane_deficits,
        )
        project, _, order, deficits = choices[lane]
        self._project_orders[lane] = order
        self._project_deficits.update({(lane, key): value for key, value in deficits.items()})
        return lane, project

    @classmethod
    def _next_turn(cls, order, costs, quantum, deficits):
        """One deficit round robin over the eligible entries of an order of turns."""
        # Jump the complete rounds in which no entry could be served.
        rounds = min(
            max(1, math.ceil((cost - deficits.get(key, 0)) / quantum(key))) for key, cost in costs.items()
        )
        for key in costs:
            deficits[key] = deficits.get(key, 0) + (rounds - 1) * quantum(key)
        for key in [key for key in order if key in costs]:
            if deficits[key] < costs[key]:
                deficits[key] += quantum(key)
            if deficits[key] >= costs[key]:
                return key
            cls._to_back(order, key)
        raise AssertionError("an eligible entry is always served within one round")

    @staticmethod
    def _to_back(order, key) -> None:
        order.remove(key)
        order.append(key)

    def _charge(self, lane, project_key, receipt, claimable) -> None:
        """Charge the claim and send each level to the back once its credit is used."""
        cost = self._job_cost(receipt.payload_bytes)
        partition = (lane, project_key)
        self._lane_deficits[lane] -= cost
        self._project_deficits[partition] -= cost
        heads = {}
        for (candidate_lane, project), rows in claimable.items():
            if candidate_lane != lane:
                continue
            head = next((row for row in rows if row.operation_id != receipt.operation_id), None)
            if head is not None:
                heads[project] = self._job_cost(head.payload_bytes)
        if project_key not in heads or self._project_deficits[partition] < heads[project_key]:
            self._to_back(self._project_orders[lane], project_key)
        if not heads or self._lane_deficits[lane] < min(heads.values()):
            self._to_back(self._lane_order, lane)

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
        waiting = self._uncapped_partitions(self._claimable_partitions(snapshot, now), snapshot)
        self._observe_waits({project for _, project in waiting}, now)

    def _observe_waits(self, waiting, now) -> None:
        """Keep one window per waiting project and count it once at five seconds."""
        self._eligible_since = {project: self._eligible_since.get(project, now) for project in waiting}
        self._starved_projects &= waiting
        for project, since in self._eligible_since.items():
            if now - since >= timedelta(seconds=5) and project not in self._starved_projects:
                self._starved_projects.add(project)
                self._starvation_windows_ge_5s += 1

    def _scheduler_state(self):
        return (
            dict(self._lane_deficits),
            list(self._lane_order),
            dict(self._project_deficits),
            {lane: list(order) for lane, order in self._project_orders.items()},
        )

    def _restore_scheduler_state(self, state) -> None:
        self._lane_deficits, self._lane_order, self._project_deficits, self._project_orders = state
