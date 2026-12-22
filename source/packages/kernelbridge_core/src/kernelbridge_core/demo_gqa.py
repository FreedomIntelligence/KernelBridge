"""Offline end-to-end 20-workload GQA Divide -> Conquer -> Combine + Context Evolution demo."""
from __future__ import annotations

import math
from typing import Any

from kernelbridge_core.context import (
    ConditionLedger,
    MilestoneReplayManager,
    RuleEntry,
    RuleStore,
    WorkingContextBuilder,
)
from kernelbridge_core.curation import ExecutionRecord, curate_knowledge_base
from kernelbridge_core.fingerprint import (
    aggregate_bucket_fingerprint,
    update_fingerprint_eval,
    update_fingerprint_profile,
)
from kernelbridge_core.hardware import ASCEND_910C, estimate_gqa_work, roofline_lower_bound
from kernelbridge_core.router import CompositeOperator, fit_route_table
from kernelbridge_core.search import (
    AdaptiveBudgetScheduler,
    Bucket,
    BucketStatus,
    WorkloadSpec,
    apply_conflict_split,
    detect_optimization_conflict,
    evaluate_guarded_merge,
    evolve_search_space,
    geomean_speedup,
    partition_workloads,
)

# 20 multi-regime Grouped-Query Attention (GQA) workloads spanning Short Decode,
# Bandwidth-limited Prefill, and Long Compute-intensive Prefill on Ascend 910C.
GQA_20_SUITE: tuple[dict[str, Any], ...] = (
    {"id": "gqa_01", "regime": "short", "shape": {"B": 60, "Sq": 1, "Sk": 64, "Nq": 32, "Nkv": 8, "D": 256, "dtype": "fp16", "causal": 0}, "sp": {"p_short": 1.25, "p_long": 0.68, "p_joint": 0.89}},
    {"id": "gqa_02", "regime": "short", "shape": {"B": 60, "Sq": 1, "Sk": 128, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 0}, "sp": {"p_short": 1.29, "p_long": 0.71, "p_joint": 0.94}},
    {"id": "gqa_03", "regime": "short", "shape": {"B": 16, "Sq": 1, "Sk": 512, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 0}, "sp": {"p_short": 1.10, "p_long": 0.94, "p_joint": 0.84}},
    {"id": "gqa_04", "regime": "short", "shape": {"B": 60, "Sq": 2, "Sk": 128, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 1}, "sp": {"p_short": 1.44, "p_long": 0.83, "p_joint": 0.99}},
    {"id": "gqa_05", "regime": "short", "shape": {"B": 16, "Sq": 1, "Sk": 512, "Nq": 96, "Nkv": 8, "D": 128, "dtype": "bf16", "causal": 0}, "sp": {"p_short": 1.11, "p_long": 0.65, "p_joint": 0.82}},
    {"id": "gqa_06", "regime": "short", "shape": {"B": 128, "Sq": 1, "Sk": 64, "Nq": 128, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 0}, "sp": {"p_short": 1.83, "p_long": 0.17, "p_joint": 1.26}},
    {"id": "gqa_07", "regime": "short", "shape": {"B": 128, "Sq": 4, "Sk": 64, "Nq": 128, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 1}, "sp": {"p_short": 3.19, "p_long": 0.39, "p_joint": 1.55}},
    {"id": "gqa_08", "regime": "bw", "shape": {"B": 2, "Sq": 128, "Sk": 128, "Nq": 32, "Nkv": 32, "D": 128, "dtype": "bf16", "causal": 1}, "sp": {"p_short": 0.11, "p_long": 1.68, "p_joint": 1.11}},
    {"id": "gqa_09", "regime": "bw", "shape": {"B": 2, "Sq": 128, "Sk": 128, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 1}, "sp": {"p_short": 0.34, "p_long": 1.60, "p_joint": 1.02}},
    {"id": "gqa_10", "regime": "bw", "shape": {"B": 2, "Sq": 128, "Sk": 128, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "bf16", "causal": 1}, "sp": {"p_short": 0.32, "p_long": 1.54, "p_joint": 0.97}},
    {"id": "gqa_11", "regime": "bw", "shape": {"B": 2, "Sq": 128, "Sk": 128, "Nq": 32, "Nkv": 8, "D": 256, "dtype": "fp16", "causal": 1}, "sp": {"p_short": 0.40, "p_long": 1.57, "p_joint": 0.94}},
    {"id": "gqa_12", "regime": "bw", "shape": {"B": 2, "Sq": 128, "Sk": 128, "Nq": 128, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 1}, "sp": {"p_short": 0.59, "p_long": 1.58, "p_joint": 0.78}},
    {"id": "gqa_13", "regime": "long", "shape": {"B": 2, "Sq": 128, "Sk": 128, "Nq": 48, "Nkv": 4, "D": 128, "dtype": "fp16", "causal": 0}, "sp": {"p_short": 0.73, "p_long": 1.83, "p_joint": 1.05}},
    {"id": "gqa_14", "regime": "long", "shape": {"B": 2, "Sq": 256, "Sk": 256, "Nq": 128, "Nkv": 8, "D": 128, "dtype": "bf16", "causal": 1}, "sp": {"p_short": 0.60, "p_long": 1.82, "p_joint": 0.55}},
    {"id": "gqa_15", "regime": "long", "shape": {"B": 2, "Sq": 256, "Sk": 256, "Nq": 128, "Nkv": 8, "D": 256, "dtype": "bf16", "causal": 1}, "sp": {"p_short": 0.53, "p_long": 1.24, "p_joint": 0.43}},
    {"id": "gqa_16", "regime": "long", "shape": {"B": 2, "Sq": 128, "Sk": 128, "Nq": 32, "Nkv": 1, "D": 128, "dtype": "fp16", "causal": 0}, "sp": {"p_short": 1.27, "p_long": 1.56, "p_joint": 1.02}},
    {"id": "gqa_17", "regime": "long", "shape": {"B": 2, "Sq": 128, "Sk": 256, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "bf16", "causal": 0}, "sp": {"p_short": 0.37, "p_long": 1.40, "p_joint": 0.88}},
    {"id": "gqa_18", "regime": "long", "shape": {"B": 2, "Sq": 512, "Sk": 512, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 1}, "sp": {"p_short": 0.17, "p_long": 1.65, "p_joint": 0.68}},
    {"id": "gqa_19", "regime": "long", "shape": {"B": 2, "Sq": 256, "Sk": 256, "Nq": 64, "Nkv": 8, "D": 128, "dtype": "bf16", "causal": 0}, "sp": {"p_short": 0.37, "p_long": 1.45, "p_joint": 0.61}},
    {"id": "gqa_20", "regime": "long", "shape": {"B": 4, "Sq": 256, "Sk": 256, "Nq": 64, "Nkv": 8, "D": 128, "dtype": "bf16", "causal": 0}, "sp": {"p_short": 0.29, "p_long": 1.61, "p_joint": 0.51}},
)


def build_gqa_workloads() -> tuple[list[WorkloadSpec], dict[str, dict[str, float]]]:
    """Construct WorkloadSpec list and simulated candidate latency tables (ms) for all 20 shapes."""
    workloads: list[WorkloadSpec] = []
    candidate_latencies: dict[str, dict[str, float]] = {
        "p_fb": {},
        "p_joint": {},
        "p_short": {},
        "p_long": {},
    }
    for row in GQA_20_SUITE:
        wid = row["id"]
        shape = dict(row["shape"])
        flops, bytes_moved = estimate_gqa_work(shape)
        rf = roofline_lower_bound(ASCEND_910C, flops=flops, bytes_moved=bytes_moved)
        # Vendor baseline sits roughly 2.2x-3.5x above hardware Roofline lower bound
        sol = rf.lower_bound_ms or 0.05
        ref_ms = round(sol * (3.2 if row["regime"] == "short" else 2.4), 6)
        workloads.append(
            WorkloadSpec(
                workload_id=wid,
                shape=shape,
                ref_latency_ms=ref_ms,
                flops=flops,
                bytes_moved=bytes_moved,
                sol_latency_ms=sol,
            )
        )
        # Fallback kernel p_fb runs reliably at ~0.95x vendor baseline across all shapes
        candidate_latencies["p_fb"][wid] = round(ref_ms / 0.95, 6)
        for name, sp in row["sp"].items():
            candidate_latencies[name][wid] = round(ref_ms / float(sp), 6)
    return workloads, candidate_latencies


def _seed_rule_store() -> RuleStore:
    """Create initial cross-operator rule store K_0 (drawn from non-GQA operators)."""
    entries = [
        RuleEntry(
            rule_id="KB-001",
            key="vector_epilogue_fusion",
            guidance="Fuse online Softmax max/sum reduction and FP32 scaling in vector registers to eliminate UB roundtrips.",
            platform="ascend",
            bottleneck="vector_compute",
            status="supported",
            mechanism_family="vector_epilogue_fusion",
            before_fingerprint={
                "bound_compute": 0.35,
                "bound_memory": 0.65,
                "onchip_pressure": 0.45,
                "pmu_compute": 0.82,
                "pmu_memory": 0.35,
                "pmu_stall": 0.25,
            },
            after_fingerprint={
                "bound_compute": 0.35,
                "bound_memory": 0.65,
                "onchip_pressure": 0.40,
                "pmu_compute": 0.60,
                "pmu_memory": 0.48,
                "pmu_stall": 0.12,
            },
            scope={"Sq": [1.0, 512.0]},
            sigma_score=1.42,
            diff_patterns=[r"online_softmax_fuse", r"fused_softmax"],
            support=[{"op_id": "layer_norm", "speedup_ratio": 1.42}],
        ),
        RuleEntry(
            rule_id="KB-002",
            key="double_buffering_large_tile",
            guidance="Enable 2-stage double-buffered DMA-Cube overlap with large KV tiles (Sk >= 128).",
            platform="ascend",
            bottleneck="gm_read_mte2",
            status="supported",
            mechanism_family="double_buffering_pipeline",
            before_fingerprint={
                "bound_compute": 0.25,
                "bound_memory": 0.75,
                "onchip_pressure": 0.50,
                "pmu_compute": 0.40,
                "pmu_memory": 0.80,
            },
            after_fingerprint={
                "bound_compute": 0.25,
                "bound_memory": 0.75,
                "onchip_pressure": 0.55,
                "pmu_compute": 0.68,
                "pmu_memory": 0.58,
            },
            scope={"Sq": [1.0, 512.0], "Sk": [64.0, 512.0]},
            exclusions=[{"Sq": [1.0, 4.0]}],
            sigma_score=1.35,
            guard="Skip on short decode (Sq <= 4): causes 192 KB UB overflow and launch overhead.",
            diff_patterns=[r"DOUBLE_BUFFER\s*=\s*2", r"TQue<.*,\s*2>"],
            support=[{"op_id": "gemm_fp16", "speedup_ratio": 1.35}],
        ),
        RuleEntry(
            rule_id="KB-003",
            key="unrolled_scalar_index_split",
            guidance="Unroll inner scalar address loops across all KV blocks unconditionally.",
            platform="ascend",
            bottleneck="gm_read_mte2",
            status="candidate",
            mechanism_family="scalar_unroll",
            before_fingerprint={
                "bound_compute": 0.25,
                "bound_memory": 0.75,
                "pmu_memory": 0.72,
            },
            scope={"Sq": [1.0, 512.0]},
            sigma_score=0.92,
            diff_patterns=[r"UNROLL_KV_LOOP"],
            contradict=[{"op_id": "rmsnorm", "speedup_ratio": 0.88, "scope": {"Sq": [1.0, 128.0]}}],
        ),
    ]
    return RuleStore(version=0, entries=entries)


def run_gqa_demo() -> dict[str, Any]:
    """Execute the full offline 20-workload GQA Divide -> Conquer -> Combine + Context Evolution workflow."""
    workloads, cand_lats = build_gqa_workloads()
    shapes = {w.workload_id: w.shape for w in workloads}
    refs = {w.workload_id: w.ref_latency_ms for w in workloads}
    sols = {w.workload_id: w.sol_latency_ms for w in workloads}
    all_wids = [w.workload_id for w in workloads]

    # ------------------------------------------------------------------
    # Stage 1: DIVIDE (6D Static Fingerprinting & Initial Partition)
    # ------------------------------------------------------------------
    initial_buckets, fingerprints = partition_workloads(
        workloads,
        ASCEND_910C,
        max_buckets=3,
        min_bucket_size=2,
        min_centroid_separation=0.65,
    )

    # ------------------------------------------------------------------
    # Stage 2: CONQUER (Adaptive G_m Scheduling, Conflict Split, Guarded Merge)
    # ------------------------------------------------------------------
    # Simulate starting from a unified root bucket with archived candidates
    # p_joint, p_short, p_long to demonstrate conflict-driven recursive splitting.
    root_bucket = Bucket(
        bucket_id="B0",
        workload_ids=list(all_wids),
        bottleneck="mixed",
        anchor_id="p_joint",
        arch_tag="joint_v1",
        best_latencies=dict(cand_lats["p_joint"]),
        best_geomean=round(geomean_speedup(cand_lats["p_joint"], refs, all_wids), 4),
    )
    root_bucket.archive_candidate({"candidate_id": "p_joint", "arch_tag": "joint_v1", "latencies": cand_lats["p_joint"]})
    root_bucket.archive_candidate({"candidate_id": "p_short", "arch_tag": "short_decode", "latencies": cand_lats["p_short"]})
    root_bucket.archive_candidate({"candidate_id": "p_long", "arch_tag": "long_prefill", "latencies": cand_lats["p_long"]})

    # Populate runtime eval + PMU feedback on fingerprints
    for row in GQA_20_SUITE:
        wid = row["id"]
        best_lat = cand_lats["p_short"][wid] if row["regime"] == "short" else cand_lats["p_long"][wid]
        fingerprints[wid] = update_fingerprint_eval(
            fingerprints[wid],
            ref_ms=refs[wid],
            latency_ms=best_lat,
            passed=True,
            candidate_sha256="sha_demo_v1",
        )
        pmu = (
            {"pipe_ratios": {"aiv_scalar_ratio": 0.45, "aiv_vec_ratio": 0.58, "aic_mte2_ratio": 0.30}}
            if row["regime"] == "short"
            else {"pipe_ratios": {"aic_mte2_ratio": 0.72, "aic_mac_ratio": 0.61, "aiv_vec_ratio": 0.42}}
        )
        fingerprints[wid] = update_fingerprint_profile(fingerprints[wid], pmu, candidate_sha256="sha_demo_v1")

    conflict = detect_optimization_conflict(
        root_bucket.workload_ids,
        shapes,
        refs,
        root_bucket.archived_candidates,
        min_side=1,
        min_specialization_ratio=1.15,
        min_tradeoff_ratio=1.03,
        fingerprints=fingerprints,
    )
    assert conflict is not None, "Expected GQA Short vs Long performance conflict"

    active_buckets: list[Bucket] = [root_bucket]
    left_bucket, right_bucket = apply_conflict_split(active_buckets, root_bucket, conflict, refs, fingerprints)
    short_bucket = left_bucket if left_bucket.anchor_id == "p_short" else right_bucket
    long_bucket_split = right_bucket if short_bucket is left_bucket else left_bucket

    # Adaptive Roofline latency-gap budget allocation G_m
    scheduler = AdaptiveBudgetScheduler(policy="roofline_headroom", exploration=0.35)
    live_buckets = [b for b in active_buckets if b.status == BucketStatus.ACTIVE.value]
    gaps = {b.bucket_id: round(scheduler.latency_gap(b, refs, sols), 6) for b in live_buckets}
    sched_scores = scheduler.scores(live_buckets, refs, sols, total_turns=10)
    next_batch = [b.bucket_id for b in scheduler.select_batch(live_buckets, refs, sols, total_turns=10, k=2)]

    # Single-workload-guarded merge check between BW and Long sub-buckets (demonstrating compatibility merge)
    bw_wids = [r["id"] for r in GQA_20_SUITE if r["regime"] == "bw"]
    long_wids = [r["id"] for r in GQA_20_SUITE if r["regime"] == "long"]
    bw_bucket = Bucket(
        bucket_id="B_bw",
        workload_ids=bw_wids,
        bottleneck="gm_read_mte2",
        anchor_id="p_long",
        arch_tag="long_prefill",
        best_latencies={w: cand_lats["p_long"][w] for w in bw_wids},
        best_geomean=round(geomean_speedup(cand_lats["p_long"], refs, bw_wids), 4),
    )
    long_bucket = Bucket(
        bucket_id="B_long",
        workload_ids=long_wids,
        bottleneck="gm_read_mte2",
        anchor_id="p_long",
        arch_tag="long_prefill",
        best_latencies={w: cand_lats["p_long"][w] for w in long_wids},
        best_geomean=round(geomean_speedup(cand_lats["p_long"], refs, long_wids), 4),
    )
    merge_ok = evaluate_guarded_merge(
        long_bucket,
        bw_bucket,
        cross_latencies={w: cand_lats["p_long"][w] for w in bw_wids},
        refs_ms=refs,
        current_round=3,
    )

    # ------------------------------------------------------------------
    # Stage 3: COMBINE (Shape-Aware Router R(w) + Out-of-Domain Fallback p_fb)
    # ------------------------------------------------------------------
    labels: dict[str, str] = {}
    for w in left_bucket.workload_ids:
        labels[w] = left_bucket.anchor_id or "p_short"
    for w in right_bucket.workload_ids:
        labels[w] = right_bucket.anchor_id or "p_long"

    route_table, route_conflicts = fit_route_table(shapes, labels, default="p_fb", include_verified_domain=True)
    composite = CompositeOperator(
        route_table=route_table,
        specialists={"p_short": "short_decode_specialist", "p_long": "long_prefill_specialist"},
        fallback="verified_general_fallback",
        enforce_domain=True,
    )
    routed_eval = composite.evaluate_suite(
        shapes,
        refs,
        lambda member, _impl, wid: cand_lats[member][wid],
        dispatch_overhead_ms=0.0,
    )
    # Test out-of-domain shape fallback protection (Sq=2048 > verified max 512)
    unseen_shape = {"B": 2, "Sq": 2048, "Sk": 2048, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 1}
    unseen_member, _, unseen_used_fb = composite.select(unseen_shape)

    # ------------------------------------------------------------------
    # Stage 4: CLOSED-LOOP CONTEXT EVOLUTION (K_v, D_t, Milestone Replay, C_t, K_{v+1})
    # ------------------------------------------------------------------
    store_v0 = _seed_rule_store()
    ledger = ConditionLedger()
    replay_mgr = MilestoneReplayManager()

    # Commit clean anchor for Short bucket
    anchor_v0 = replay_mgr.commit_anchor(
        short_bucket.bucket_id,
        step=10,
        sources={"gqa_kernel.py": "def gqa_short(q, k, v):\n    return basic_softmax(q, k, v)\n"},
        latencies=short_bucket.best_latencies,
        geomean=short_bucket.best_geomean,
        arch_tag="short_v0",
        technique_tags=("head_packing",),
    )

    # Simulate UB overflow hard constraint on Short bucket -> record in D_t & trigger Milestone Replay
    ledger.record_failure(
        short_bucket.workload_ids,
        failure_kind="resource",
        error_summary="UB capacity overflow: 224 KB exceeds 192 KB per-AIV limit when double_buffering_large_tile enabled on Sq<=4",
        technique_tags=("double_buffering_large_tile",),
        step=11,
    )
    should_rb, rb_reason = replay_mgr.should_replay(failure_kind="resource")
    restored_src, restored_anchor = replay_mgr.replay(
        short_bucket.bucket_id, step=11, reason=rb_reason, ledger=ledger
    )

    # Record a soft slowdown warning and later clear it via verified improvement
    ledger.record_regression(
        short_bucket.workload_ids,
        technique_tags=("vector_epilogue_fusion",),
        ratio=0.91,
        step=12,
    )
    retracted_entries = ledger.record_improvement(
        short_bucket.workload_ids,
        technique_tags=("vector_epilogue_fusion",),
        step=13,
    )

    # Fingerprint-indexed retrieval for Short bucket (KB-002 excluded by X_e: Sq in [1, 4])
    short_fp = aggregate_bucket_fingerprint(fingerprints, short_bucket.workload_ids)
    short_ranges = {"Sq": [1.0, 4.0], "Sk": [64.0, 512.0]}
    retrieval_short = store_v0.retrieve(
        short_fp["vector"],
        platform="ascend",
        shape_ranges=short_ranges,
        bottleneck=short_fp["dominant_bottleneck"],
        top_k=3,
        query_coverage=short_fp["axis_coverage"],
        workload_count=short_fp["workload_count"],
    )
    search_space = evolve_search_space(
        short_bucket.bucket_id,
        short_fp,
        retrieved_rules=retrieval_short.selected,
        hard_constraints=[c for c in ledger.entries if c.kind == "hard_constraint"],
    )
    ctx_builder = WorkingContextBuilder(max_chars=4000)
    working_ctx = ctx_builder.build(
        op_id="gqa",
        bucket_id=short_bucket.bucket_id,
        platform="ascend",
        workload_ids=short_bucket.workload_ids,
        bucket_fingerprint=short_fp,
        ledger=ledger,
        retrieved_rules=retrieval_short.selected,
        anchor=anchor_v0,
        search_space=search_space.to_dict(),
        external_log_ref="logs/step_11_ub_overflow.log",
        kb_version=store_v0.version,
    )

    # Code-diff verified offline curation (K_0 -> K_1): Add, Strengthen, Narrow, Retire
    records = [
        # Strengthen KB-001 (real code diff adopts online_softmax_fuse)
        ExecutionRecord(
            record_id="rec_strengthen",
            op_id="gqa",
            platform="ascend",
            before_source="def run():\n    return basic_softmax()\n",
            after_source="def run():\n    return online_softmax_fuse()\n",
            before_fingerprint=short_fp["vector"],
            after_fingerprint={**short_fp["vector"], "pmu_compute": 0.58},
            speedup_ratio=1.55,
            passed=True,
            scope={"Sq": [1.0, 4.0]},
            cited_rule_ids=("KB-001",),
            technique_tags=("vector_epilogue_fusion",),
            bottleneck="vector_compute",
        ),
        # Narrow KB-002 (real code diff uses DOUBLE_BUFFER = 2 on small-Sk mid-Sq -> adds new exclusion region)
        ExecutionRecord(
            record_id="rec_narrow",
            op_id="gqa",
            platform="ascend",
            before_source="DOUBLE_BUFFER = 1\n",
            after_source="DOUBLE_BUFFER = 2\n",
            before_fingerprint=short_fp["vector"],
            after_fingerprint=short_fp["vector"],
            speedup_ratio=0.72,
            passed=False,
            scope={"Sq": [8.0, 32.0], "Sk": [64.0, 128.0]},
            cited_rule_ids=("KB-002",),
            failure_kind="resource",
        ),
        # Retire KB-003 (second independent operator regression with UNROLL_KV_LOOP)
        ExecutionRecord(
            record_id="rec_retire",
            op_id="gqa",
            platform="ascend",
            before_source="for i in range(n): pass\n",
            after_source="UNROLL_KV_LOOP = True\nfor i in range(n): pass\n",
            before_fingerprint=short_fp["vector"],
            after_fingerprint=short_fp["vector"],
            speedup_ratio=0.81,
            passed=True,
            scope={"Sq": [128.0, 512.0]},
            cited_rule_ids=("KB-003",),
        ),
        # Add new verified rule (head_group_packing)
        ExecutionRecord(
            record_id="rec_add",
            op_id="gqa",
            platform="ascend",
            before_source="def dispatch(): return single_head()\n",
            after_source="def dispatch(): return head_group_packing(group=4)\n",
            before_fingerprint=short_fp["vector"],
            after_fingerprint={**short_fp["vector"], "control_pressure": 0.12},
            speedup_ratio=1.49,
            passed=True,
            scope={"Sq": [1.0, 4.0]},
            technique_tags=("head_group_packing",),
            bottleneck="launch",
            guidance_hint="Pack GQA query heads sharing one KV head into a single vector block on short decode.",
            diff_patterns=(r"head_group_packing",),
        ),
    ]
    store_v1, curation_report = curate_knowledge_base(store_v0, records, min_support_ops=2)

    baselines = {
        "p_short_geomean": round(geomean_speedup(cand_lats["p_short"], refs, all_wids), 2),
        "p_joint_geomean": round(geomean_speedup(cand_lats["p_joint"], refs, all_wids), 2),
        "p_long_geomean": round(geomean_speedup(cand_lats["p_long"], refs, all_wids), 2),
        "routed_geomean": round(routed_eval["geomean_speedup"], 2),
        "short_regime_geomean": round(
            geomean_speedup(cand_lats["p_short"], refs, [r["id"] for r in GQA_20_SUITE if r["regime"] == "short"]), 2
        ),
        "bw_regime_geomean": round(
            geomean_speedup(cand_lats["p_long"], refs, bw_wids), 2
        ),
        "long_regime_geomean": round(
            geomean_speedup(cand_lats["p_long"], refs, long_wids), 2
        ),
    }
    return {
        "hardware": ASCEND_910C.to_dict(),
        "suite_size": len(workloads),
        "divide": {
            "initial_bucket_count": len(initial_buckets),
            "initial_buckets": [
                {"bucket_id": b.bucket_id, "bottleneck": b.bottleneck, "count": len(b.workload_ids)}
                for b in initial_buckets
            ],
        },
        "conquer": {
            "conflict_predicate": conflict.predicate,
            "conflict_gain_ratio": conflict.gain_ratio,
            "left_bucket": {
                "bucket_id": left_bucket.bucket_id,
                "specialist": left_bucket.anchor_id,
                "count": len(left_bucket.workload_ids),
                "geomean": round(left_bucket.best_geomean, 2),
            },
            "right_bucket": {
                "bucket_id": right_bucket.bucket_id,
                "specialist": right_bucket.anchor_id,
                "count": len(right_bucket.workload_ids),
                "geomean": round(right_bucket.best_geomean, 2),
            },
            "latency_gaps_ms": gaps,
            "scheduler_scores": sched_scores,
            "scheduled_batch": next_batch,
            "guarded_merge_bw_into_long": merge_ok.to_dict(),
        },
        "combine": {
            "route_table": route_table.to_dict(),
            "route_conflicts": route_conflicts,
            "baselines_vs_routed": baselines,
            "out_of_domain_check": {
                "shape": unseen_shape,
                "selected_member": unseen_member,
                "used_fallback": unseen_used_fb,
            },
        },
        "context_evolution": {
            "retrieval_short_selected": [e.rule_id for e in retrieval_short.selected],
            "retrieval_short_skipped": retrieval_short.skipped,
            "milestone_replay_triggered": should_rb,
            "milestone_replay_reason": rb_reason,
            "restored_anchor_id": restored_anchor.anchor_id,
            "restored_files": sorted(restored_src),
            "retracted_soft_dt_ids": [e.entry_id for e in retracted_entries],
            "working_context_chars": working_ctx.total_chars,
            "working_context_max_chars": working_ctx.max_chars,
            "curation_v0_to_v1": curation_report.to_dict(),
            "store_v1_version": store_v1.version,
        },
    }


def format_demo_report(result: dict[str, Any]) -> str:
    """Format a concise human-readable summary of the offline 20-workload GQA demo."""
    b = result["combine"]["baselines_vs_routed"]
    conq = result["conquer"]
    ctx = result["context_evolution"]
    cur = ctx["curation_v0_to_v1"]
    lines = [
        "=== KernelBridge End-to-End Offline Demo (20-Workload GQA on Ascend 910C) ===",
        f"Hardware: {result['hardware']['name']} (ridge I* = {result['hardware']['ridge_point']} FLOPs/byte)",
        "",
        "[1. DIVIDE] 6D Static Fingerprinting & Partitioning:",
        f"  Initial buckets: {result['divide']['initial_bucket_count']} -> "
        + ", ".join(f"{x['bucket_id']}({x['bottleneck']}:{x['count']})" for x in result["divide"]["initial_buckets"]),
        "",
        "[2. CONQUER] Conflict Split, Adaptive G_m Budgeting & Guarded Merge:",
        f"  Conflict split predicate: {conq['conflict_predicate']} (gain={conq['conflict_gain_ratio']:.2f}x)",
        f"  Left bucket:  {conq['left_bucket']['specialist']} on {conq['left_bucket']['count']} shapes -> {conq['left_bucket']['geomean']:.2f}x",
        f"  Right bucket: {conq['right_bucket']['specialist']} on {conq['right_bucket']['count']} shapes -> {conq['right_bucket']['geomean']:.2f}x",
        f"  Adaptive G_m schedule order: {conq['scheduled_batch']} (gaps_ms={conq['latency_gaps_ms']})",
        f"  Guarded merge (BW -> Long): accepted={conq['guarded_merge_bw_into_long']['accepted']} "
        f"(merged_geomean={conq['guarded_merge_bw_into_long']['merged_geomean']:.2f}x)",
        "",
        "[3. COMBINE] Shape Router R(w) & Fallback Guard p_fb:",
        f"  p_short: {b['p_short_geomean']:.2f}x | p_joint: {b['p_joint_geomean']:.2f}x | p_long: {b['p_long_geomean']:.2f}x | Routed: {b['routed_geomean']:.2f}x",
        f"  Regime GeoMeans: Short={b['short_regime_geomean']:.2f}x, BW={b['bw_regime_geomean']:.2f}x, Long={b['long_regime_geomean']:.2f}x",
        f"  Out-of-domain guard (Sq=2048): routed to '{result['combine']['out_of_domain_check']['selected_member']}' "
        f"(fallback={result['combine']['out_of_domain_check']['used_fallback']})",
        "",
        "[4. CONTEXT EVOLUTION] Fingerprint Retrieval, Milestone Replay & K_0 -> K_1 Curation:",
        f"  Short-bucket retrieval selected={ctx['retrieval_short_selected']}, skipped={ctx['retrieval_short_skipped']}",
        f"  Milestone Replay: triggered={ctx['milestone_replay_triggered']} ({ctx['milestone_replay_reason']}) -> restored {ctx['restored_anchor_id']}",
        f"  Editable D_t retracted outdated slowdown rules: {ctx['retracted_soft_dt_ids']}",
        f"  Bounded working context C_t: {ctx['working_context_chars']}/{ctx['working_context_max_chars']} chars",
        f"  Code-diff verified curation (v{cur['from_version']}->v{cur['to_version']}): "
        f"added={cur['added']}, strengthened={cur['strengthened']}, narrowed={cur['narrowed']}, retired={cur['retired']}",
    ]
    return "\n".join(lines)
