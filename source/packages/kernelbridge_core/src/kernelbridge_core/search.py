"""Roofline-guided parallel divide-and-conquer search: Divide, Conquer, Split, Merge."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence

from kernelbridge_core.fingerprint import (
    BOTTLENECK_GROUPS,
    PerformanceFingerprint,
    average_fingerprint_vectors,
    build_static_fingerprint,
    fingerprint_distance,
    fingerprint_similarity,
    normalize_tag,
)
from kernelbridge_core.hardware import HardwareSpec
from kernelbridge_core.router import (
    best_fingerprint_split,
    candidate_splits,
    routing_features,
)

MAX_ARCHIVED_CANDIDATES = 12


class BucketStatus(str, Enum):
    ACTIVE = "active"
    FROZEN = "frozen"
    FALLBACK = "fallback"
    RETIRED = "retired"


class SchedulingPolicy(str, Enum):
    ROOFLINE_HEADROOM = "roofline_headroom"
    ABSOLUTE_LATENCY = "absolute_latency"
    ROUND_ROBIN = "round_robin"


_BOTTLENECK_MECHANISMS: dict[str, tuple[str, ...]] = {
    "compute": ("matrix_tiling_reuse", "l0_ping_pong_pipeline", "vector_epilogue_fusion", "compute_instruction_scheduling"),
    "cube_compute": ("matrix_tiling_reuse", "l0_ping_pong_pipeline", "cube_vector_overlap", "k_axis_tiling"),
    "compute_cube_bound": ("matrix_tiling_reuse", "l0_ping_pong_pipeline", "cube_vector_overlap", "k_axis_tiling"),
    "vector_compute": ("vector_epilogue_fusion", "algebraic_simplification", "fp32_cast_reduction", "vector_mask_packing"),
    "compute_vec_bound": ("vector_epilogue_fusion", "algebraic_simplification", "fp32_cast_reduction", "vector_mask_packing"),
    "memory": ("data_movement_coalescing", "double_buffering_pipeline", "kv_cache_reuse", "memory_layout_optimization"),
    "gm_read_mte2": ("data_movement_coalescing", "double_buffering_pipeline", "kv_cache_reuse", "l2_locality_tiling"),
    "memory_mte2_bound": ("data_movement_coalescing", "double_buffering_pipeline", "kv_cache_reuse", "l2_locality_tiling"),
    "gm_write_mte3": ("epilogue_store_coalescing", "ub_write_fusion", "workspace_roundtrip_elimination"),
    "memory_mte3_bound": ("epilogue_store_coalescing", "ub_write_fusion", "workspace_roundtrip_elimination"),
    "mte1_l1_l0_bound": ("l1_l0_layout_alignment", "onchip_buffer_blocking", "l1_tile_reuse"),
    "mte1_bound": ("l1_l0_layout_alignment", "onchip_buffer_blocking", "l1_tile_reuse"),
    "launch": ("operator_fusion", "head_batch_packing", "persistent_kernel", "lightweight_tiling_kernel"),
    "scalar_overhead": ("scalar_index_hoisting", "sync_control_hoisting", "lightweight_tiling_kernel"),
    "ub_or_launch_stall": ("sync_barrier_reduction", "ub_bank_conflict_avoidance", "onchip_buffer_blocking", "lightweight_tiling_kernel"),
    "cuda_decode_latency": ("triton_split_k_decode", "kv_cache_reuse", "sm90_async_pipelining"),
    "cuda_dram_bandwidth": ("online_softmax_tiled_flash", "kv_cache_reuse", "sm90_async_pipelining"),
    "cuda_tensor_compute": ("causal_block_skip", "fast_exp2_softmax", "sm90_async_pipelining", "matrix_tiling_reuse"),
    "balanced_or_mixed": ("cube_vector_overlap", "double_buffering_pipeline", "tail_straggler_balancing"),
    "mixed": ("double_buffering_pipeline", "matrix_tiling_reuse", "data_movement_coalescing"),
    "unknown": ("baseline_correctness_tiling", "data_movement_coalescing", "matrix_tiling_reuse"),
}


@dataclass(frozen=True)
class WorkloadSpec:
    """Declarative specification of one workload w in suite W."""

    workload_id: str
    shape: dict[str, Any]
    ref_latency_ms: float
    flops: float | None = None
    bytes_moved: float | None = None
    sol_latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkloadSpec:
        return cls(
            workload_id=str(data["workload_id"]),
            shape=dict(data["shape"]),
            ref_latency_ms=float(data["ref_latency_ms"]),
            flops=float(data["flops"]) if data.get("flops") is not None else None,
            bytes_moved=float(data["bytes_moved"]) if data.get("bytes_moved") is not None else None,
            sol_latency_ms=float(data["sol_latency_ms"]) if data.get("sol_latency_ms") is not None else None,
        )


@dataclass
class Bucket:
    """Disjoint workload bucket W_m searched independently in Conquer."""

    bucket_id: str
    workload_ids: list[str]
    bottleneck: str
    status: str = BucketStatus.ACTIVE.value
    anchor_id: str | None = None
    arch_tag: str = "unnamed"
    best_latencies: dict[str, float] = field(default_factory=dict)
    best_geomean: float = 0.0
    attempts: int = 0
    selection_attempts: int = 0
    attempts_since_improvement: int = 0
    infeasible_attempts: int = 0
    merge_blocked_until: int = 0
    parent_bucket: str | None = None
    archived_candidates: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_solution(self) -> bool:
        return self.anchor_id is not None and set(self.best_latencies) >= set(self.workload_ids)

    def archive_candidate(self, candidate: Mapping[str, Any], *, max_archived: int = MAX_ARCHIVED_CANDIDATES) -> None:
        """Retain up to max_archived (default 12) recent valid candidates for conflict detection."""
        cid = str(candidate.get("candidate_id") or candidate.get("sha256") or candidate.get("anchor_id") or "")
        if cid:
            self.archived_candidates = [
                c for c in self.archived_candidates if str(c.get("candidate_id") or "") != cid
            ]
        self.archived_candidates.append(dict(candidate))
        if len(self.archived_candidates) > max_archived:
            self.archived_candidates = self.archived_candidates[-max_archived:]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def geomean_speedup(
    latencies: Mapping[str, float],
    refs_ms: Mapping[str, float],
    workload_ids: Sequence[str],
) -> float:
    """Compute geometric mean speedup over vendor baseline across workload_ids."""
    if not workload_ids:
        return 0.0
    logs = [math.log(float(refs_ms[w]) / float(latencies[w])) for w in workload_ids]
    return math.exp(sum(logs) / float(len(logs)))


def partition_workloads(
    workloads: Sequence[WorkloadSpec],
    hardware: HardwareSpec,
    *,
    max_buckets: int = 4,
    min_bucket_size: int = 1,
    min_centroid_separation: float = 0.75,
) -> tuple[list[Bucket], dict[str, PerformanceFingerprint]]:
    """Divide stage (Eq. 4): group by static Roofline regime, then split divergent fingerprints."""
    if max_buckets < 1:
        raise ValueError("max_buckets must be >= 1")
    fingerprints: dict[str, PerformanceFingerprint] = {}
    shapes: dict[str, dict[str, Any]] = {}
    regime_groups: dict[str, list[str]] = {}
    for wl in workloads:
        fp = build_static_fingerprint(
            wl.workload_id,
            wl.shape,
            hardware,
            flops=wl.flops,
            bytes_moved=wl.bytes_moved,
            sol_override_ms=wl.sol_latency_ms,
        )
        fingerprints[wl.workload_id] = fp
        shapes[wl.workload_id] = wl.shape
        regime = fp.bounds.theoretical_bottleneck or "unknown"
        regime_groups.setdefault(regime, []).append(wl.workload_id)

    # Order groups deterministically: launch -> memory -> compute -> unknown
    regime_order = {"launch": 0, "memory": 1, "compute": 2, "unknown": 3}
    groups: list[tuple[str, list[str]]] = [
        (regime, sorted(wids))
        for regime, wids in sorted(regime_groups.items(), key=lambda kv: (regime_order.get(kv[0], 9), kv[0]))
    ]

    # If static Roofline alone creates more groups than max_buckets, merge smallest adjacent groups.
    while len(groups) > max_buckets:
        groups.sort(key=lambda item: (len(item[1]), item[0]))
        r1, w1 = groups.pop(0)
        r2, w2 = groups.pop(0)
        merged_regime = r1 if r1 == r2 else "mixed"
        groups.append((merged_regime, sorted(w1 + w2)))

    # Refine any bucket whose internal 6D static fingerprints diverge strongly.
    static_vectors = {wid: fp.to_vector(include_runtime=False, vector_mode="static_6d") for wid, fp in fingerprints.items()}
    while len(groups) < max_buckets:
        best_candidate: tuple[float, int, str, list[str], list[str]] | None = None
        for idx, (regime, wids) in enumerate(groups):
            if len(wids) < 2 * max(1, min_bucket_size):
                continue
            split = best_fingerprint_split(wids, shapes, static_vectors, min_side=min_bucket_size)
            if split is None:
                continue
            _, left, right, total_gain, centroid_dist = split
            if centroid_dist < min_centroid_separation:
                continue
            if best_candidate is None or total_gain > best_candidate[0]:
                best_candidate = (total_gain, idx, regime, left, right)
        if best_candidate is None:
            break
        _, idx, regime, left, right = best_candidate
        groups.pop(idx)
        groups.insert(idx, (regime, sorted(right)))
        groups.insert(idx, (regime, sorted(left)))

    buckets = [
        Bucket(bucket_id=f"B{i + 1}", workload_ids=wids, bottleneck=regime)
        for i, (regime, wids) in enumerate(groups)
    ]
    return buckets, fingerprints


class AdaptiveBudgetScheduler:
    """Conquer stage scheduler prioritizing buckets by remaining Roofline latency gap G_m (Eq. 6)."""

    def __init__(self, policy: str = SchedulingPolicy.ROOFLINE_HEADROOM.value, exploration: float = 0.35) -> None:
        self.policy = SchedulingPolicy(policy)
        self.exploration = max(0.0, float(exploration))

    def latency_gap(
        self,
        bucket: Bucket,
        refs_ms: Mapping[str, float],
        sol_ms: Mapping[str, float | None],
    ) -> float:
        """Compute Eq. (6): G_m = sum_{w in W_m} max(0, tau(p_m, w) - L(w))."""
        if not bucket.has_solution:
            return sum(float(refs_ms[w]) for w in bucket.workload_ids)
        latencies = [float(bucket.best_latencies[w]) for w in bucket.workload_ids]
        if self.policy == SchedulingPolicy.ROOFLINE_HEADROOM:
            sols = [sol_ms.get(w) for w in bucket.workload_ids]
            if all(s is not None for s in sols):
                return sum(max(0.0, lat - float(s)) for lat, s in zip(latencies, sols) if s is not None)
        return sum(latencies)

    def scores(
        self,
        buckets: Sequence[Bucket],
        refs_ms: Mapping[str, float],
        sol_ms: Mapping[str, float | None],
        total_turns: int,
    ) -> dict[str, float]:
        gaps = {b.bucket_id: self.latency_gap(b, refs_ms, sol_ms) for b in buckets}
        norm = sum(gaps.values()) or 1.0
        out: dict[str, float] = {}
        for b in buckets:
            if b.has_solution:
                penalty = 1.0 / (1.0 + 0.25 * b.attempts_since_improvement)
            else:
                penalty = 1.0 / (1.0 + 0.5 * b.infeasible_attempts)
            bonus = self.exploration * math.sqrt(math.log(1.0 + max(0, total_turns)) / (1.0 + b.attempts))
            out[b.bucket_id] = round((gaps[b.bucket_id] / norm) * penalty + bonus, 8)
        return out

    def select_batch(
        self,
        buckets: Sequence[Bucket],
        refs_ms: Mapping[str, float],
        sol_ms: Mapping[str, float | None],
        total_turns: int,
        k: int = 1,
    ) -> list[Bucket]:
        active = [b for b in buckets if b.status == BucketStatus.ACTIVE.value]
        if not active or k <= 0:
            return []
        unvisited = sorted(
            [b for b in active if b.attempts == 0 and b.selection_attempts == 0],
            key=lambda b: (sum(float(refs_ms[w]) for w in b.workload_ids), b.bucket_id),
            reverse=True,
        )
        visited = [b for b in active if b not in unvisited]
        if self.policy == SchedulingPolicy.ROUND_ROBIN:
            visited_ranked = sorted(visited, key=lambda b: (b.attempts + b.selection_attempts, b.bucket_id))
        else:
            sc = self.scores(active, refs_ms, sol_ms, total_turns)
            visited_ranked = sorted(visited, key=lambda b: (round(sc[b.bucket_id], 12), b.bucket_id), reverse=True)
        return (unvisited + visited_ranked)[: max(1, int(k))]

    def select(
        self,
        buckets: Sequence[Bucket],
        refs_ms: Mapping[str, float],
        sol_ms: Mapping[str, float | None],
        total_turns: int,
    ) -> Bucket | None:
        batch = self.select_batch(buckets, refs_ms, sol_ms, total_turns, k=1)
        return batch[0] if batch else None


@dataclass(frozen=True)
class ConflictSplit:
    """Verified cross-workload optimization conflict justifying recursive bucket split."""

    predicate: dict[str, Any]
    left_workloads: list[str]
    right_workloads: list[str]
    left_candidate: dict[str, Any]
    right_candidate: dict[str, Any]
    shared_candidate: dict[str, Any]
    shared_geomean: float
    specialized_geomean: float
    gain_ratio: float
    left_advantage_ratio: float
    right_advantage_ratio: float
    fingerprint_separation: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite_pos(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fv = float(value)
    return fv if math.isfinite(fv) and fv > 0.0 else None


def detect_optimization_conflict(
    workload_ids: Sequence[str],
    shapes: Mapping[str, Mapping[str, Any]],
    refs_ms: Mapping[str, float],
    candidates: Sequence[Mapping[str, Any]],
    *,
    min_side: int = 1,
    min_specialization_ratio: float = 1.15,
    min_tradeoff_ratio: float = 1.03,
    fingerprints: Mapping[str, PerformanceFingerprint] | None = None,
) -> ConflictSplit | None:
    """Detect conflicting candidate tradeoffs across observable shape predicates (Appendix B.2)."""
    ordered = sorted(workload_ids)
    if len(ordered) < 2 * max(1, min_side):
        return None
    valid: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, cand in enumerate(candidates[-MAX_ARCHIVED_CANDIDATES:]):
        lats = cand.get("latencies")
        if not isinstance(lats, Mapping):
            continue
        if not all(_finite_pos(lats.get(w)) is not None and _finite_pos(refs_ms.get(w)) is not None for w in ordered):
            continue
        cid = str(cand.get("candidate_id") or cand.get("sha256") or cand.get("anchor_id") or f"cand_{idx}")
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        valid.append({**dict(cand), "candidate_id": cid, "latencies": {w: float(lats[w]) for w in ordered}})
    if len(valid) < 2:
        return None

    shared_best = max(valid, key=lambda c: (geomean_speedup(c["latencies"], refs_ms, ordered), c["candidate_id"]))
    shared_geo = geomean_speedup(shared_best["latencies"], refs_ms, ordered)
    if shared_geo <= 0.0:
        return None

    numeric, categorical = routing_features({w: shapes[w] for w in ordered})
    splits = candidate_splits(ordered, shapes, numeric, categorical)
    if not splits:
        return None

    fp_vecs = {w: fingerprints[w].to_vector() for w in ordered if fingerprints and w in fingerprints}
    best_choice: tuple[tuple[Any, ...], ConflictSplit] | None = None
    for key, spec, left, right in splits:
        if len(left) < min_side or len(right) < min_side:
            continue
        best_l = max(valid, key=lambda c: (geomean_speedup(c["latencies"], refs_ms, left), c["candidate_id"]))
        best_r = max(valid, key=lambda c: (geomean_speedup(c["latencies"], refs_ms, right), c["candidate_id"]))
        if best_l["candidate_id"] == best_r["candidate_id"]:
            continue
        l_on_l = geomean_speedup(best_l["latencies"], refs_ms, left)
        r_on_l = geomean_speedup(best_r["latencies"], refs_ms, left)
        r_on_r = geomean_speedup(best_r["latencies"], refs_ms, right)
        l_on_r = geomean_speedup(best_l["latencies"], refs_ms, right)
        left_adv = l_on_l / r_on_l if r_on_l > 0.0 else 0.0
        right_adv = r_on_r / l_on_r if l_on_r > 0.0 else 0.0
        if left_adv < min_tradeoff_ratio or right_adv < min_tradeoff_ratio:
            continue
        comb_logs = [math.log(float(refs_ms[w]) / best_l["latencies"][w]) for w in left] + [
            math.log(float(refs_ms[w]) / best_r["latencies"][w]) for w in right
        ]
        spec_geo = math.exp(sum(comb_logs) / float(len(comb_logs)))
        gain_ratio = spec_geo / shared_geo
        if gain_ratio < min_specialization_ratio:
            continue
        fp_sep = 0.0
        if fp_vecs:
            l_mean = average_fingerprint_vectors([fp_vecs[w] for w in left if w in fp_vecs])
            r_mean = average_fingerprint_vectors([fp_vecs[w] for w in right if w in fp_vecs])
            fp_sep = fingerprint_distance(l_mean, r_mean)
        conflict = ConflictSplit(
            predicate=spec,
            left_workloads=list(left),
            right_workloads=list(right),
            left_candidate=best_l,
            right_candidate=best_r,
            shared_candidate=shared_best,
            shared_geomean=round(shared_geo, 6),
            specialized_geomean=round(spec_geo, 6),
            gain_ratio=round(gain_ratio, 6),
            left_advantage_ratio=round(left_adv, 6),
            right_advantage_ratio=round(right_adv, 6),
            fingerprint_separation=round(fp_sep, 6),
        )
        rank = (round(-gain_ratio, 12), round(-fp_sep, 12), key)
        if best_choice is None or rank < best_choice[0]:
            best_choice = (rank, conflict)
    return best_choice[1] if best_choice is not None else None


def apply_conflict_split(
    buckets: list[Bucket],
    parent: Bucket,
    conflict: ConflictSplit,
    refs_ms: Mapping[str, float],
    fingerprints: Mapping[str, PerformanceFingerprint] | None = None,
) -> tuple[Bucket, Bucket]:
    """Retire parent bucket and seed two child buckets from their winning specialist snapshots."""
    existing_nums = [
        int(b.bucket_id[1:]) for b in buckets if b.bucket_id.startswith("B") and b.bucket_id[1:].isdigit()
    ]
    next_seq = max(existing_nums, default=len(buckets)) + 1

    def _infer_bottleneck(wids: Sequence[str]) -> str:
        if not fingerprints:
            return parent.bottleneck
        bns = {
            fingerprints[w].runtime.dominant_bottleneck or fingerprints[w].bounds.theoretical_bottleneck
            for w in wids
            if w in fingerprints
        }
        bns.discard("unknown")
        if len(bns) == 1:
            return next(iter(bns))
        return "mixed" if len(bns) > 1 else parent.bottleneck

    left_lats = {w: float(conflict.left_candidate["latencies"][w]) for w in conflict.left_workloads}
    right_lats = {w: float(conflict.right_candidate["latencies"][w]) for w in conflict.right_workloads}
    left_bucket = Bucket(
        bucket_id=f"B{next_seq}",
        workload_ids=sorted(conflict.left_workloads),
        bottleneck=_infer_bottleneck(conflict.left_workloads),
        anchor_id=str(conflict.left_candidate.get("candidate_id") or f"seed_{next_seq}"),
        arch_tag=str(conflict.left_candidate.get("arch_tag") or conflict.left_candidate.get("candidate_id") or "specialist"),
        best_latencies=left_lats,
        best_geomean=round(geomean_speedup(left_lats, refs_ms, conflict.left_workloads), 6),
        parent_bucket=parent.bucket_id,
    )
    right_bucket = Bucket(
        bucket_id=f"B{next_seq + 1}",
        workload_ids=sorted(conflict.right_workloads),
        bottleneck=_infer_bottleneck(conflict.right_workloads),
        anchor_id=str(conflict.right_candidate.get("candidate_id") or f"seed_{next_seq + 1}"),
        arch_tag=str(conflict.right_candidate.get("arch_tag") or conflict.right_candidate.get("candidate_id") or "specialist"),
        best_latencies=right_lats,
        best_geomean=round(geomean_speedup(right_lats, refs_ms, conflict.right_workloads), 6),
        parent_bucket=parent.bucket_id,
    )
    parent.status = BucketStatus.RETIRED.value
    buckets.extend([left_bucket, right_bucket])
    return left_bucket, right_bucket


@dataclass(frozen=True)
class MergeDecision:
    """Result of single-workload-guarded bucket merge check (Appendix B.2)."""

    accepted: bool
    reason: str
    keeper_id: str
    absorbed_id: str
    cross_geomean: float
    absorbed_geomean: float
    worst_single_ratio: float
    merged_geomean: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_guarded_merge(
    keeper: Bucket,
    other: Bucket,
    cross_latencies: Mapping[str, float],
    refs_ms: Mapping[str, float],
    *,
    current_round: int,
    merge_tolerance: float = 0.02,
    max_single_regression: float = 0.08,
    cooldown_rounds: int = 2,
    require_same_arch: bool = True,
    require_same_bottleneck: bool = True,
) -> MergeDecision:
    """Verify and optionally execute a single-workload-guarded merge of `other` into `keeper`."""
    if not keeper.has_solution or not other.has_solution:
        return MergeDecision(False, "missing_solution", keeper.bucket_id, other.bucket_id, 0.0, other.best_geomean, 0.0)
    if keeper.merge_blocked_until > current_round or other.merge_blocked_until > current_round:
        return MergeDecision(False, "cooldown_active", keeper.bucket_id, other.bucket_id, 0.0, other.best_geomean, 0.0)
    if require_same_arch and keeper.arch_tag != other.arch_tag:
        return MergeDecision(False, "arch_mismatch", keeper.bucket_id, other.bucket_id, 0.0, other.best_geomean, 0.0)
    if require_same_bottleneck and keeper.bottleneck != other.bottleneck:
        return MergeDecision(False, "bottleneck_mismatch", keeper.bucket_id, other.bucket_id, 0.0, other.best_geomean, 0.0)
    if any(_finite_pos(cross_latencies.get(w)) is None for w in other.workload_ids):
        keeper.merge_blocked_until = other.merge_blocked_until = current_round + cooldown_rounds + 1
        return MergeDecision(False, "missing_cross_latency", keeper.bucket_id, other.bucket_id, 0.0, other.best_geomean, 0.0)

    cross = {w: float(cross_latencies[w]) for w in other.workload_ids}
    cross_geo = geomean_speedup(cross, refs_ms, other.workload_ids)
    other_geo = other.best_geomean or geomean_speedup(other.best_latencies, refs_ms, other.workload_ids)
    single_ratios = [
        float(other.best_latencies[w]) / cross[w]
        for w in other.workload_ids
        if w in other.best_latencies and cross[w] > 0.0
    ]
    worst_single = min(single_ratios) if single_ratios else 1.0

    if cross_geo < other_geo * (1.0 - merge_tolerance):
        keeper.merge_blocked_until = other.merge_blocked_until = current_round + cooldown_rounds + 1
        return MergeDecision(
            False,
            "geomean_loss_exceeded",
            keeper.bucket_id,
            other.bucket_id,
            round(cross_geo, 6),
            round(other_geo, 6),
            round(worst_single, 6),
        )
    if worst_single < 1.0 - max_single_regression:
        keeper.merge_blocked_until = other.merge_blocked_until = current_round + cooldown_rounds + 1
        return MergeDecision(
            False,
            "single_workload_regression_exceeded",
            keeper.bucket_id,
            other.bucket_id,
            round(cross_geo, 6),
            round(other_geo, 6),
            round(worst_single, 6),
        )

    keeper.workload_ids = sorted(set(keeper.workload_ids) | set(other.workload_ids))
    keeper.best_latencies.update(cross)
    keeper.best_geomean = round(geomean_speedup(keeper.best_latencies, refs_ms, keeper.workload_ids), 6)
    other.status = BucketStatus.RETIRED.value
    return MergeDecision(
        True,
        "merged",
        keeper.bucket_id,
        other.bucket_id,
        round(cross_geo, 6),
        round(other_geo, 6),
        round(worst_single, 6),
        merged_geomean=keeper.best_geomean,
    )


@dataclass
class SearchSpaceState:
    """Within-run search-space evolution guided by live profiling fingerprint (Appendix B.3)."""

    bucket_id: str
    dominant_bottleneck: str
    previous_bottleneck: str | None = None
    bottleneck_shifted: bool = False
    active_mechanisms: list[str] = field(default_factory=list)
    prioritized: list[dict[str, Any]] = field(default_factory=list)
    expanded: list[str] = field(default_factory=list)
    pruned: list[dict[str, str]] = field(default_factory=list)
    matched_rule_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evolve_search_space(
    bucket_id: str,
    bucket_fp: Mapping[str, Any],
    *,
    previous_state: SearchSpaceState | None = None,
    retrieved_rules: Sequence[Any] = (),
    hard_constraints: Sequence[Any] = (),
    tried_arch_tags: Sequence[str] = (),
    refuted_directions: Sequence[str] = (),
    fingerprint_vector_mode: str = "coverage_weighted",
) -> SearchSpaceState:
    """Update active optimization mechanisms as bottlenecks and constraints evolve."""
    dominant = str(bucket_fp.get("dominant_bottleneck") or "unknown")
    prev_bn = previous_state.dominant_bottleneck if previous_state is not None else None
    shifted = bool(
        prev_bn
        and prev_bn != "unknown"
        and dominant != "unknown"
        and BOTTLENECK_GROUPS.get(prev_bn, prev_bn) != BOTTLENECK_GROUPS.get(dominant, dominant)
    )
    vec = dict(bucket_fp.get("vector") or {})
    prev_active = set(previous_state.active_mechanisms) if previous_state is not None else set()

    blocked: dict[str, str] = {}
    for hc in hard_constraints:
        tags = getattr(hc, "technique_tags", None)
        if tags is None and isinstance(hc, Mapping):
            tags = hc.get("technique_tags", ())
        fkind = getattr(hc, "failure_kind", None) if not isinstance(hc, Mapping) else hc.get("failure_kind")
        for tag in tags or ():
            norm = normalize_tag(tag)
            if norm:
                blocked[norm] = f"hard_constraint:{fkind or 'failure'}"
    for ref in refuted_directions:
        norm = normalize_tag(ref)
        if norm and norm not in blocked:
            blocked[norm] = "refuted"

    scores: dict[str, float] = {}
    sources: dict[str, str] = {}
    for idx, mech in enumerate(_BOTTLENECK_MECHANISMS.get(dominant, _BOTTLENECK_MECHANISMS["unknown"])):
        scores[mech] = max(scores.get(mech, 0.0), 0.70 - 0.06 * idx)
        sources.setdefault(mech, f"bottleneck:{dominant}")

    # Constraint-triggered expansions (Appendix B.3 thresholds)
    if vec.get("onchip_pressure", 0.0) >= 0.55:
        scores["onchip_buffer_blocking"] = max(scores.get("onchip_buffer_blocking", 0.0), 0.78)
        sources.setdefault("onchip_buffer_blocking", "fingerprint:onchip_pressure")
    if vec.get("alignment_pressure", 0.0) >= 0.25:
        scores["aligned_vector_tail_padding"] = max(scores.get("aligned_vector_tail_padding", 0.0), 0.68)
        sources.setdefault("aligned_vector_tail_padding", "fingerprint:alignment_pressure")
    if vec.get("control_pressure", 0.0) >= 0.50:
        scores["lightweight_tiling_kernel"] = max(scores.get("lightweight_tiling_kernel", 0.0), 0.72)
        sources.setdefault("lightweight_tiling_kernel", "fingerprint:control_pressure")

    matched_rules: list[str] = []
    for rule in retrieved_rules:
        kind = getattr(rule, "kind", None) if not isinstance(rule, Mapping) else rule.get("kind")
        key = getattr(rule, "key", None) if not isinstance(rule, Mapping) else rule.get("key")
        mech_fam = getattr(rule, "mechanism_family", None) if not isinstance(rule, Mapping) else rule.get("mechanism_family")
        rid = getattr(rule, "rule_id", None) if not isinstance(rule, Mapping) else rule.get("rule_id")
        before_fp = getattr(rule, "before_fingerprint", None) if not isinstance(rule, Mapping) else rule.get("before_fingerprint")
        reward_summary = getattr(rule, "reward_summary", None) if not isinstance(rule, Mapping) else rule.get("reward_summary")
        status = getattr(rule, "status", "candidate") if not isinstance(rule, Mapping) else rule.get("status", "candidate")
        bn = getattr(rule, "bottleneck", "unknown") if not isinstance(rule, Mapping) else rule.get("bottleneck", "unknown")

        mech = normalize_tag(mech_fam or key or "")
        if not mech:
            continue
        if status == "retired":
            blocked.setdefault(mech, f"rule:{rid or 'retired'}")
            continue
        if kind == "hard_constraint":
            continue
        if isinstance(reward_summary, Mapping):
            mean_eff = _finite_pos(reward_summary.get("mean_effect"))
            neg_c = int(reward_summary.get("negative_count") or 0)
            pos_c = int(reward_summary.get("positive_count") or 0)
            if mean_eff is not None and mean_eff < 0.98 and neg_c > pos_c:
                blocked.setdefault(mech, f"negative_reward:{rid or mech}")
                continue
        sim = (
            fingerprint_similarity(
                vec,
                before_fp,
                vector_mode=fingerprint_vector_mode,
                query_coverage=bucket_fp.get("axis_coverage"),
                workload_count=bucket_fp.get("workload_count"),
            )
            if (vec and isinstance(before_fp, Mapping) and before_fp)
            else 0.0
        )
        bn_match = 0.20 if BOTTLENECK_GROUPS.get(str(bn), str(bn)) == BOTTLENECK_GROUPS.get(dominant, dominant) else 0.0
        reward_bonus = 0.0
        if isinstance(reward_summary, Mapping):
            mean_eff = _finite_pos(reward_summary.get("mean_effect"))
            if mean_eff is not None and mean_eff > 1.0:
                reward_bonus = min(0.25, math.log(mean_eff))
        card_score = 0.45 + 0.40 * sim + bn_match + reward_bonus + (0.08 if status == "supported" else 0.0)
        if card_score > scores.get(mech, 0.0):
            scores[mech] = card_score
            sources[mech] = f"rule:{rid}" if rid else "rule"
        if rid and (sim > 0.0 or bn_match > 0.0):
            matched_rules.append(str(rid))

    tried_norm = {normalize_tag(t) for t in tried_arch_tags if normalize_tag(t)}
    pruned_map: dict[str, str] = {}
    prioritized: list[dict[str, Any]] = []
    if shifted and prev_bn:
        for old_mech in _BOTTLENECK_MECHANISMS.get(prev_bn, ()):
            if old_mech not in scores and old_mech in prev_active:
                pruned_map.setdefault(old_mech, f"bottleneck_shifted:{prev_bn}->{dominant}")
    for mech, reason in blocked.items():
        pruned_map.setdefault(mech, reason)
    for mech, sc in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0])):
        if mech in blocked:
            pruned_map.setdefault(mech, blocked[mech])
            continue
        adj = sc - (0.15 if mech in tried_norm else 0.0)
        prioritized.append({"mechanism": mech, "score": round(max(0.0, adj), 4), "source": sources.get(mech, "fingerprint")})
    prioritized.sort(key=lambda row: (-row["score"], row["mechanism"]))
    active = [row["mechanism"] for row in prioritized[:8]]
    expanded = [m for m in active if m not in prev_active]
    pruned = [{"mechanism": m, "reason": r} for m, r in sorted(pruned_map.items())]
    return SearchSpaceState(
        bucket_id=bucket_id,
        dominant_bottleneck=dominant,
        previous_bottleneck=prev_bn,
        bottleneck_shifted=shifted,
        active_mechanisms=active,
        prioritized=prioritized[:8],
        expanded=expanded,
        pruned=pruned[:10],
        matched_rule_ids=list(dict.fromkeys(matched_rules))[:8],
    )
