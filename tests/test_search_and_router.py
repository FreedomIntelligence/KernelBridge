"""Unit tests for Divide-and-Conquer partitioning, G_m scheduler, split/merge, and shape router."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE_SRC = ROOT / "source" / "packages" / "kernelbridge_core" / "src"
if str(CORE_SRC) not in sys.path:
    sys.path.insert(0, str(CORE_SRC))

from kernelbridge_core.hardware import ASCEND_910C, estimate_gqa_work
from kernelbridge_core.router import CompositeOperator, RouteTable, fit_route_table
from kernelbridge_core.search import (
    AdaptiveBudgetScheduler,
    Bucket,
    BucketStatus,
    WorkloadSpec,
    apply_conflict_split,
    detect_optimization_conflict,
    evaluate_guarded_merge,
    evolve_search_space,
    partition_workloads,
)


class TestSearchAndRouter(unittest.TestCase):
    def _sample_workloads(self) -> list[WorkloadSpec]:
        raw = [
            ("short_1", {"B": 64, "Sq": 1, "Sk": 64, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16"}, 0.12),
            ("short_2", {"B": 128, "Sq": 2, "Sk": 64, "Nq": 64, "Nkv": 8, "D": 128, "dtype": "fp16"}, 0.18),
            ("mem_1", {"B": 2, "Sq": 128, "Sk": 128, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16"}, 0.45),
            ("mem_2", {"B": 2, "Sq": 128, "Sk": 256, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16"}, 0.65),
            ("comp_1", {"B": 2, "Sq": 512, "Sk": 512, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16"}, 2.40),
            ("comp_2", {"B": 4, "Sq": 512, "Sk": 512, "Nq": 64, "Nkv": 8, "D": 128, "dtype": "fp16"}, 4.80),
        ]
        out = []
        for wid, shape, ref_ms in raw:
            flops, nbytes = estimate_gqa_work(shape)
            out.append(WorkloadSpec(wid, shape, ref_ms, flops=flops, bytes_moved=nbytes))
        return out

    def test_divide_and_adaptive_gm_scheduler(self) -> None:
        wls = self._sample_workloads()
        buckets, fps = partition_workloads(wls, ASCEND_910C, max_buckets=3)
        self.assertEqual(len(buckets), 3)
        covered = sorted(w for b in buckets for w in b.workload_ids)
        self.assertEqual(covered, sorted(w.workload_id for w in wls))

        refs = {w.workload_id: w.ref_latency_ms for w in wls}
        sols = {w.workload_id: fps[w.workload_id].bounds.sol_ms for w in wls}

        # Give each bucket a verified solution with different remaining Roofline gaps G_m
        for b in buckets:
            b.anchor_id = f"m_{b.bucket_id}"
            b.attempts = 2
            if "comp_1" in b.workload_ids:
                # Huge remaining gap
                b.best_latencies = {w: refs[w] * 1.5 for w in b.workload_ids}
            else:
                # Nearly at hardware SoL
                b.best_latencies = {w: (sols[w] or 0.01) * 1.02 for w in b.workload_ids}

        sched = AdaptiveBudgetScheduler(policy="roofline_headroom", exploration=0.1)
        picked = sched.select(buckets, refs, sols, total_turns=10)
        self.assertIsNotNone(picked)
        self.assertIn("comp_1", picked.workload_ids)

    def test_conflict_driven_split_and_child_seeding(self) -> None:
        wls = self._sample_workloads()
        shapes = {w.workload_id: w.shape for w in wls}
        refs = {w.workload_id: w.ref_latency_ms for w in wls}
        all_wids = [w.workload_id for w in wls]

        # Candidate A wins short (2.0x), loses long (0.4x); Candidate B wins long (2.0x), loses short (0.4x)
        cand_a = {
            "candidate_id": "p_short",
            "arch_tag": "short_spec",
            "latencies": {w: (refs[w] / 2.0 if w.startswith("short") else refs[w] / 0.4) for w in all_wids},
        }
        cand_b = {
            "candidate_id": "p_long",
            "arch_tag": "long_spec",
            "latencies": {w: (refs[w] / 0.4 if w.startswith("short") else refs[w] / 2.0) for w in all_wids},
        }
        root = Bucket("B0", all_wids, "mixed", anchor_id="p_long", best_latencies=cand_b["latencies"])
        root.archive_candidate(cand_a)
        root.archive_candidate(cand_b)

        conflict = detect_optimization_conflict(all_wids, shapes, refs, root.archived_candidates)
        self.assertIsNotNone(conflict)
        self.assertGreaterEqual(conflict.gain_ratio, 1.15)
        self.assertGreaterEqual(conflict.left_advantage_ratio, 1.03)
        self.assertGreaterEqual(conflict.right_advantage_ratio, 1.03)

        buckets = [root]
        left, right = apply_conflict_split(buckets, root, conflict, refs)
        self.assertEqual(root.status, BucketStatus.RETIRED.value)
        self.assertEqual({left.anchor_id, right.anchor_id}, {"p_short", "p_long"})
        self.assertAlmostEqual(left.best_geomean, 2.0, places=3)
        self.assertAlmostEqual(right.best_geomean, 2.0, places=3)

    def test_single_workload_guarded_merge(self) -> None:
        refs = {"w1": 1.0, "w2": 1.0, "w3": 1.0, "w4": 1.0}
        keeper = Bucket(
            "B1", ["w1", "w2"], "memory", anchor_id="m1", arch_tag="tiled_v1",
            best_latencies={"w1": 0.5, "w2": 0.5}, best_geomean=2.0,
        )
        other = Bucket(
            "B2", ["w3", "w4"], "memory", anchor_id="m2", arch_tag="tiled_v1",
            best_latencies={"w3": 0.5, "w4": 0.5}, best_geomean=2.0,
        )
        # Case 1: Geomean passes (~2.0x), BUT w4 regresses by 15% (> 8% single-workload guard!) -> MUST REJECT
        bad_cross = {"w3": 0.42, "w4": 0.59}  # ratio on w4 = 0.50 / 0.59 = 0.847 (< 0.92)
        rej = evaluate_guarded_merge(keeper, other, bad_cross, refs, current_round=5, cooldown_rounds=2)
        self.assertFalse(rej.accepted)
        self.assertEqual(rej.reason, "single_workload_regression_exceeded")
        self.assertEqual(keeper.merge_blocked_until, 8)

        # Case 2: Blocked during cooldown
        cd = evaluate_guarded_merge(keeper, other, {"w3": 0.5, "w4": 0.5}, refs, current_round=6)
        self.assertFalse(cd.accepted)
        self.assertEqual(cd.reason, "cooldown_active")

        # Case 3: After cooldown, both geomean (<=2% loss) and single workloads (<=8% loss) pass -> ACCEPTED
        good_cross = {"w3": 0.505, "w4": 0.505}
        ok = evaluate_guarded_merge(keeper, other, good_cross, refs, current_round=9)
        self.assertTrue(ok.accepted)
        self.assertEqual(other.status, BucketStatus.RETIRED.value)
        self.assertEqual(keeper.workload_ids, ["w1", "w2", "w3", "w4"])

    def test_search_space_evolution(self) -> None:
        fp_stage1 = {
            "dominant_bottleneck": "gm_read_mte2",
            "vector": {"onchip_pressure": 0.70, "alignment_pressure": 0.50, "control_pressure": 0.60},
            "workload_count": 4,
            "axis_coverage": {"onchip_pressure": 4},
        }
        s1 = evolve_search_space("B1", fp_stage1, tried_arch_tags=["data_movement_coalescing"])
        self.assertIn("onchip_buffer_blocking", s1.active_mechanisms)
        self.assertIn("aligned_vector_tail_padding", s1.active_mechanisms)
        self.assertIn("lightweight_tiling_kernel", s1.active_mechanisms)

        # Bottleneck shifts from memory -> compute: old exhausted memory directions pruned
        fp_stage2 = {
            "dominant_bottleneck": "cube_compute",
            "vector": {"onchip_pressure": 0.20, "alignment_pressure": 0.0, "control_pressure": 0.10},
            "workload_count": 4,
            "axis_coverage": {"onchip_pressure": 4},
        }
        s2 = evolve_search_space(
            "B1", fp_stage2, previous_state=s1,
            hard_constraints=[{"technique_tags": ["k_axis_tiling"], "failure_kind": "resource"}],
        )
        self.assertTrue(s2.bottleneck_shifted)
        pruned_mechs = {p["mechanism"] for p in s2.pruned}
        self.assertIn("k_axis_tiling", pruned_mechs)
        self.assertNotIn("k_axis_tiling", s2.active_mechanisms)

    def test_shape_router_verified_domain_and_codegen(self) -> None:
        shapes = {
            "w1": {"Sq": 1, "D": 128, "dtype": "fp16"},
            "w2": {"Sq": 4, "D": 128, "dtype": "fp16"},
            "w3": {"Sq": 128, "D": 128, "dtype": "fp16"},
            "w4": {"Sq": 512, "D": 128, "dtype": "fp16"},
        }
        labels = {"w1": "p_short", "w2": "p_short", "w3": "p_long", "w4": "p_long"}
        table, conflicts = fit_route_table(shapes, labels, default="p_fb", include_verified_domain=True)
        self.assertEqual(conflicts, [])
        self.assertEqual(table.mismatches(shapes, labels), [])
        self.assertEqual(table.route_safe({"Sq": 2, "D": 128, "dtype": "fp16"}), "p_short")
        self.assertEqual(table.route_safe({"Sq": 256, "D": 128, "dtype": "fp16"}), "p_long")

        # Out-of-domain shape MUST fall back to p_fb!
        self.assertEqual(table.route_safe({"Sq": 4096, "D": 128, "dtype": "fp16"}, enforce_domain=True), "p_fb")

        # Round-trip JSON + generated standalone Python router
        rt = RouteTable.from_dict(table.to_dict())
        self.assertEqual(rt.canonical_json(), table.canonical_json())
        ns: dict[str, object] = {}
        exec(rt.render_python(), ns)
        self.assertEqual(ns["select_member_safe"]({"Sq": 2, "D": 128}), "p_short")
        self.assertEqual(ns["select_member_safe"]({"Sq": 4096, "D": 128}), "p_fb")

        # CompositeOperator evaluation
        comp = CompositeOperator(rt, {"p_short": "S", "p_long": "L"}, fallback="FB", enforce_domain=True)
        member, impl, used_fb = comp.select({"Sq": 4096, "D": 128})
        self.assertEqual((member, impl, used_fb), ("p_fb", "FB", True))


if __name__ == "__main__":
    unittest.main()
