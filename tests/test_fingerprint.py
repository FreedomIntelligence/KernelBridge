"""Unit tests for 6D static fingerprinting, cross-platform PMU mapping, and Eq. 11 similarity."""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE_SRC = ROOT / "source" / "packages" / "kernelbridge_core" / "src"
if str(CORE_SRC) not in sys.path:
    sys.path.insert(0, str(CORE_SRC))

from kernelbridge_core.fingerprint import (
    FINGERPRINT_VECTOR_MODES,
    aggregate_bucket_fingerprint,
    bottleneck_shift_bonus,
    build_static_fingerprint,
    dominant_pressure,
    filter_fingerprint_vector,
    fingerprint_similarity,
    parse_msprof_csv,
    parse_ncu_csv,
    update_fingerprint_eval,
    update_fingerprint_profile,
)
from kernelbridge_core.hardware import (
    ASCEND_910C,
    NVIDIA_H100,
    HardwareSpec,
    estimate_gqa_work,
    resolve_hardware,
    roofline_lower_bound,
)


class TestHardwareAndFingerprint(unittest.TestCase):
    def test_hardware_presets_and_roofline_regimes(self) -> None:
        self.assertAlmostEqual(ASCEND_910C.ridge_point, 175.0, places=3)
        self.assertAlmostEqual(NVIDIA_H100.ridge_point, 989e12 / 3350e9, places=2)
        custom = resolve_hardware(
            {
                "preset": "ascend_910c",
                "name": "custom_npu",
                "peak_tflops": 320.0,
            }
        )
        self.assertEqual(custom.name, "custom_npu")
        self.assertAlmostEqual(custom.ridge_point, 200.0, places=3)

        # Tiny workload -> launch-bound
        rf_launch = roofline_lower_bound(ASCEND_910C, flops=1e6, bytes_moved=1e4)
        self.assertEqual(rf_launch.regime, "launch")
        self.assertAlmostEqual(rf_launch.lower_bound_ms or 0.0, ASCEND_910C.launch_overhead_ms, places=6)

        # High memory traffic, low intensity -> memory-bound
        rf_mem = roofline_lower_bound(ASCEND_910C, flops=1e10, bytes_moved=5e8)
        self.assertEqual(rf_mem.regime, "memory")

        # High arithmetic intensity above ridge -> compute-bound
        rf_comp = roofline_lower_bound(ASCEND_910C, flops=5e12, bytes_moved=1e10)
        self.assertEqual(rf_comp.regime, "compute")
        self.assertGreater(rf_comp.arithmetic_intensity or 0.0, ASCEND_910C.ridge_point)

    def test_static_6d_fingerprint_and_unobserved_masking(self) -> None:
        shape = {"B": 2, "Sq": 256, "Sk": 256, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16", "causal": 1}
        flops, nbytes = estimate_gqa_work(shape)
        fp = build_static_fingerprint("w_long", shape, ASCEND_910C, flops=flops, bytes_moved=nbytes)
        vec = fp.to_vector(include_runtime=True, vector_mode="full")

        expected_static = {
            "bound_compute",
            "bound_memory",
            "onchip_pressure",
            "alignment_pressure",
            "control_pressure",
            "precision_pressure",
        }
        self.assertTrue(expected_static.issubset(vec.keys()))
        self.assertAlmostEqual(vec["bound_compute"] + vec["bound_memory"], 1.0, places=5)
        self.assertEqual(vec["alignment_pressure"], 0.0)
        self.assertEqual(vec["precision_pressure"], 1.0)
        # Unobserved runtime/PMU axes must be omitted (masked), NEVER zero-filled.
        for rt_key in ("log_speedup", "sol_gap", "pmu_compute", "pmu_memory", "pmu_onchip", "pmu_control", "pmu_stall"):
            self.assertNotIn(rt_key, vec)

        # Unaligned dimension produces nonzero alignment_pressure
        unaligned_fp = build_static_fingerprint("w_odd", {"D": 130, "M": 64, "dtype": "fp32"}, NVIDIA_H100)
        uvec = unaligned_fp.to_vector(include_runtime=False)
        self.assertGreater(uvec["alignment_pressure"], 0.0)
        self.assertEqual(uvec["precision_pressure"], 0.0)

    def test_cross_platform_pmu_mapping_and_invariants(self) -> None:
        shape = {"B": 2, "Sq": 128, "Sk": 128, "Nq": 32, "Nkv": 8, "D": 128, "dtype": "fp16"}
        flops, nbytes = estimate_gqa_work(shape)
        fp0 = build_static_fingerprint("w1", shape, ASCEND_910C, flops=flops, bytes_moved=nbytes)
        fp_eval = update_fingerprint_eval(fp0, ref_ms=1.0, latency_ms=0.5, passed=True, candidate_sha256="sha_a")
        self.assertAlmostEqual(fp_eval.runtime.speedup or 0.0, 2.0, places=4)
        self.assertEqual(fp_eval.runtime.timing_authority, "profiler_off_only")

        # Ascend msprof CSV parsing + update
        msprof_csv = (
            "Op Name,Task Duration(us),Block Dim,aic_mac_ratio,aic_mte2_ratio,aic_mte1_ratio,aiv_vec_ratio,aiv_scalar_ratio\n"
            "GqaKernel,420.5,48,0.22,0.81,0.35,0.40,0.12\n"
        )
        ms_rows = list(parse_msprof_csv(msprof_csv))
        self.assertEqual(len(ms_rows), 1)
        self.assertEqual(ms_rows[0]["dominant_bottleneck"], "memory_mte2_bound")

        fp_prof = update_fingerprint_profile(fp_eval, ms_rows[0], candidate_sha256="sha_a")
        v_prof = fp_prof.to_vector(include_runtime=True, vector_mode="logical_13d")
        self.assertAlmostEqual(v_prof["pmu_memory"], 0.81, places=4)
        self.assertAlmostEqual(v_prof["pmu_compute"], 0.40, places=4)
        self.assertAlmostEqual(v_prof["pmu_onchip"], 0.35, places=4)
        self.assertAlmostEqual(v_prof["pmu_control"], 0.12, places=4)
        # pmu_stall was never observed -> must remain masked
        self.assertNotIn("pmu_stall", v_prof)

        # Invariant 1: Failed build increments failure_count without wiping clean anchor latency/PMU
        fp_fail = update_fingerprint_eval(fp_prof, ref_ms=1.0, latency_ms=None, passed=False, failure_kind="compile")
        self.assertEqual(fp_fail.runtime.failure_count, 1)
        self.assertEqual(fp_fail.runtime.latency_ms, 0.5)
        self.assertEqual(fp_fail.runtime.dominant_bottleneck, "memory_mte2_bound")

        # Invariant 2: Profile from a mismatched SHA is rejected
        fp_wrong_sha = update_fingerprint_profile(fp_prof, {"pipe_ratios": {"aic_mac_ratio": 0.99}}, candidate_sha256="sha_other")
        self.assertAlmostEqual(fp_wrong_sha.runtime.pipe_ratios["aic_mac_ratio"], 0.22, places=4)

        # Invariant 3: New passing SHA clears stale PMU ratios
        fp_new = update_fingerprint_eval(fp_prof, ref_ms=1.0, latency_ms=0.4, passed=True, candidate_sha256="sha_b")
        self.assertEqual(fp_new.runtime.pipe_ratios, {})
        self.assertIsNone(fp_new.runtime.dominant_bottleneck)

        # NVIDIA ncu CSV parsing + mapping
        ncu_csv = (
            "Kernel Name,gpu__time_duration.sum,sm__throughput.avg.pct_of_peak_sustained_elapsed,dram__throughput.avg.pct_of_peak_sustained_elapsed\n"
            ",us,%,%\n"
            "flash_gqa_sm90,180.0,78.5,31.0\n"
        )
        ncu_rows = list(parse_ncu_csv(ncu_csv))
        self.assertEqual(len(ncu_rows), 1)
        fp_cuda = build_static_fingerprint("w_cuda", shape, NVIDIA_H100, flops=flops, bytes_moved=nbytes)
        fp_cuda = update_fingerprint_profile(fp_cuda, ncu_rows[0])
        v_cuda = fp_cuda.to_vector(include_runtime=True, vector_mode="runtime_5d")
        self.assertAlmostEqual(v_cuda["pmu_compute"], 0.785, places=4)
        self.assertAlmostEqual(v_cuda["pmu_memory"], 0.31, places=4)
        self.assertEqual(fp_cuda.runtime.dominant_bottleneck, "cuda_tensor_compute")

    def test_eq11_similarity_and_ablation_modes(self) -> None:
        a = {
            "bound_compute": 0.20,
            "bound_memory": 0.80,
            "onchip_pressure": 0.40,
            "pmu_memory": 0.82,
            "pmu_compute": 0.35,
            "log_speedup": 0.45,
            "pipe_mte2": 0.82,
        }
        b_close = {
            "bound_compute": 0.22,
            "bound_memory": 0.78,
            "onchip_pressure": 0.42,
            "pmu_memory": 0.80,
            "pmu_compute": 0.38,
            "log_speedup": 0.40,
            "pipe_mte2": 0.80,
        }
        b_far = {
            "bound_compute": 0.90,
            "bound_memory": 0.10,
            "onchip_pressure": 0.95,
            "pmu_memory": 0.10,
            "pmu_compute": 0.92,
            "log_speedup": -0.30,
            "pipe_mte2": 0.10,
        }
        for mode in FINGERPRINT_VECTOR_MODES:
            filtered = filter_fingerprint_vector(a, mode)
            self.assertIsInstance(filtered, dict)
            sim_self = fingerprint_similarity(a, a, vector_mode=mode)
            self.assertAlmostEqual(sim_self, 1.0, places=5)
            sim_close = fingerprint_similarity(a, b_close, vector_mode=mode)
            sim_far = fingerprint_similarity(a, b_far, vector_mode=mode)
            self.assertGreater(sim_close, sim_far)

        # Disjoint observed axes return exactly 0.0
        self.assertEqual(fingerprint_similarity({"pmu_compute": 0.8}, {"bound_compute": 0.8}, vector_mode="full"), 0.0)

        # Coverage weighting discounts partially observed query axes
        sim_full_cov = fingerprint_similarity(
            a, b_close, vector_mode="coverage_weighted",
            query_coverage={k: 4 for k in a}, workload_count=4,
        )
        sim_half_cov = fingerprint_similarity(
            a, b_close, vector_mode="coverage_weighted",
            query_coverage={k: 2 for k in a}, workload_count=4,
        )
        self.assertGreater(sim_full_cov, sim_half_cov)

        # Dominant pressure & bottleneck shift bonus
        self.assertEqual(dominant_pressure(a), "bound_memory")
        bonus = bottleneck_shift_bonus(a, {"bound_memory": 0.80}, {"bound_memory": 0.40})
        self.assertGreater(bonus, 0.0)

        # Bucket aggregation
        fp1 = build_static_fingerprint("w1", {"D": 128, "dtype": "fp16"}, ASCEND_910C, flops=1e11, bytes_moved=1e10)
        fp2 = build_static_fingerprint("w2", {"D": 256, "dtype": "fp16"}, ASCEND_910C, flops=1e11, bytes_moved=1e10)
        agg = aggregate_bucket_fingerprint({"w1": fp1, "w2": fp2}, ["w1", "w2"])
        self.assertEqual(agg["workload_count"], 2)
        self.assertEqual(agg["dominant_bottleneck"], "memory")
        self.assertEqual(agg["axis_coverage"]["bound_memory"], 2)


if __name__ == "__main__":
    unittest.main()
