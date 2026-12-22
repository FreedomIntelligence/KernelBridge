"""End-to-end offline 20-workload GQA workflow, CLI invocation, and installer verification tests."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE_SRC = ROOT / "source" / "packages" / "kernelbridge_core" / "src"
if str(CORE_SRC) not in sys.path:
    sys.path.insert(0, str(CORE_SRC))

from kernelbridge_core.demo_gqa import run_gqa_demo


class TestWorkflowE2EAndCLI(unittest.TestCase):
    def test_gqa_20_workload_demo_matches_paper_metrics(self) -> None:
        result = run_gqa_demo()
        self.assertEqual(result["suite_size"], 20)
        b = result["combine"]["baselines_vs_routed"]
        self.assertAlmostEqual(b["p_short_geomean"], 0.63, places=2)
        self.assertAlmostEqual(b["p_joint_geomean"], 0.85, places=2)
        self.assertAlmostEqual(b["p_long_geomean"], 1.09, places=2)
        self.assertAlmostEqual(b["routed_geomean"], 1.54, places=2)
        self.assertAlmostEqual(b["short_regime_geomean"], 1.49, places=2)
        self.assertAlmostEqual(b["bw_regime_geomean"], 1.59, places=2)
        self.assertAlmostEqual(b["long_regime_geomean"], 1.56, places=2)

        # Out-of-domain fallback verified
        ood = result["combine"]["out_of_domain_check"]
        self.assertEqual(ood["selected_member"], "p_fb")
        self.assertTrue(ood["used_fallback"])

        # Context evolution verified: retrieval exclusion, Milestone Replay, D_t retraction, 4-way curation
        ctx = result["context_evolution"]
        self.assertEqual(ctx["retrieval_short_selected"][0], "KB-001")
        self.assertEqual(ctx["retrieval_short_skipped"]["KB-002"], "excluded_shape_region")
        self.assertTrue(ctx["milestone_replay_triggered"])
        self.assertEqual(len(ctx["retracted_soft_dt_ids"]), 1)
        self.assertLessEqual(ctx["working_context_chars"], ctx["working_context_max_chars"])

        cur = ctx["curation_v0_to_v1"]
        self.assertEqual(cur["added"], ["KB-004"])
        self.assertEqual(cur["strengthened"], ["KB-001"])
        self.assertEqual(cur["narrowed"], ["KB-002"])
        self.assertEqual(cur["retired"], ["KB-003"])

    def test_kernelagent_workflow_cli_subcommands(self) -> None:
        launcher = ROOT / "kernelagent"
        # 1. demo --json
        proc = subprocess.run(
            [str(launcher), "workflow", "demo", "--json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        demo_json = json.loads(proc.stdout)
        self.assertEqual(demo_json["suite_size"], 20)
        self.assertAlmostEqual(demo_json["combine"]["baselines_vs_routed"]["routed_geomean"], 1.54, places=2)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            wl_path = tmp_dir / "workloads.json"
            wl_path.write_text(
                json.dumps(
                    {
                        "workloads": [
                            {"workload_id": "w1", "shape": {"B": 64, "Sq": 1, "Sk": 64, "D": 128, "dtype": "fp16"}, "ref_latency_ms": 0.1, "flops": 2e9, "bytes_moved": 1e8},
                            {"workload_id": "w2", "shape": {"B": 2, "Sq": 512, "Sk": 512, "D": 128, "dtype": "fp16"}, "ref_latency_ms": 2.0, "flops": 4e12, "bytes_moved": 1e10},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            # 2. fingerprint
            fp_proc = subprocess.run(
                [str(launcher), "workflow", "fingerprint", "--input", str(wl_path), "--hardware", "ascend_910c"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            fp_out = json.loads(fp_proc.stdout)
            self.assertEqual(set(fp_out["workloads"].keys()), {"w1", "w2"})

            # 3. partition
            part_proc = subprocess.run(
                [str(launcher), "workflow", "partition", "--input", str(wl_path), "--hardware", "ascend_910c"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            part_out = json.loads(part_proc.stdout)
            self.assertGreaterEqual(len(part_out["buckets"]), 2)
            self.assertIn("tree", part_out["route_table"])

            # 4. context + 5. curate
            store_path = tmp_dir / "store.json"
            store_path.write_text(
                json.dumps(
                    {
                        "version": 0,
                        "entries": [
                            {
                                "rule_id": "KB-001",
                                "key": "fuse_softmax",
                                "guidance": "Fuse online softmax.",
                                "platform": "ascend",
                                "bottleneck": "vector_compute",
                                "before_fingerprint": {"bound_memory": 0.7, "pmu_compute": 0.85},
                                "sigma_score": 1.4,
                                "diff_patterns": ["fuse_softmax"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            query_path = tmp_dir / "query.json"
            query_path.write_text(json.dumps({"vector": {"bound_memory": 0.7, "pmu_compute": 0.84}}), encoding="utf-8")
            ctx_proc = subprocess.run(
                [str(launcher), "workflow", "context", "--store", str(store_path), "--query", str(query_path), "--platform", "ascend", "--json"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            ctx_out = json.loads(ctx_proc.stdout)
            self.assertEqual(ctx_out["retrieval"]["selected_ids"], ["KB-001"])

            rec_path = tmp_dir / "records.json"
            rec_path.write_text(
                json.dumps(
                    [
                        {
                            "record_id": "r1",
                            "op_id": "gqa",
                            "platform": "ascend",
                            "before_source": "def f(): return slow()\n",
                            "after_source": "def f(): return fuse_softmax()\n",
                            "before_fingerprint": {"bound_memory": 0.7, "pmu_compute": 0.85},
                            "after_fingerprint": {"bound_memory": 0.7, "pmu_compute": 0.50},
                            "speedup_ratio": 1.5,
                            "passed": True,
                            "cited_rule_ids": ["KB-001"],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            next_store_path = tmp_dir / "store_v1.json"
            cur_proc = subprocess.run(
                [str(launcher), "workflow", "curate", "--store", str(store_path), "--records", str(rec_path), "--output", str(next_store_path)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            cur_out = json.loads(cur_proc.stdout)
            self.assertEqual(cur_out["next_store_version"], 1)
            self.assertEqual(cur_out["report"]["strengthened"], ["KB-001"])
            self.assertTrue(next_store_path.is_file())

    def test_install_verify_only_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "install.py"), "--verify-only"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Source delivery verified", proc.stdout)


if __name__ == "__main__":
    unittest.main()
