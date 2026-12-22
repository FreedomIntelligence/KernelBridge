"""Unit tests for K_v retrieval, D_t ledger, Milestone Replay, bounded C_t, and code-diff curation."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE_SRC = ROOT / "source" / "packages" / "kernelbridge_core" / "src"
KNOWLEDGE_SRC = ROOT / "source" / "packages" / "knowledge" / "src"
for p in (CORE_SRC, KNOWLEDGE_SRC):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from kernelbridge_core.context import (
    ConditionLedger,
    MilestoneReplayManager,
    RuleEntry,
    RuleStore,
    WorkingContextBuilder,
    sources_digest,
)
from kernelbridge_core.curation import (
    ExecutionRecord,
    curate_knowledge_base,
    verify_code_diff_adoption,
)


class TestContextAndCuration(unittest.TestCase):
    def _build_store(self) -> RuleStore:
        return RuleStore(
            version=0,
            entries=[
                RuleEntry(
                    rule_id="KB-001",
                    key="online_softmax_fusion",
                    guidance="Fuse Softmax max/sum reduction in registers.",
                    platform="ascend",
                    bottleneck="vector_compute",
                    status="candidate",
                    before_fingerprint={"bound_memory": 0.7, "pmu_compute": 0.85, "pmu_memory": 0.30},
                    after_fingerprint={"bound_memory": 0.7, "pmu_compute": 0.55, "pmu_memory": 0.45},
                    scope={"Sq": [1.0, 512.0]},
                    sigma_score=1.40,
                    diff_patterns=[r"fused_online_softmax"],
                    support=[{"op_id": "layer_norm", "speedup_ratio": 1.40}],
                ),
                RuleEntry(
                    rule_id="KB-002",
                    key="double_buffer_tile",
                    guidance="Use 2-stage double buffering for large KV tiles.",
                    platform="ascend",
                    bottleneck="gm_read_mte2",
                    status="supported",
                    before_fingerprint={"bound_memory": 0.75, "pmu_memory": 0.80, "pmu_compute": 0.35},
                    scope={"Sq": [1.0, 512.0]},
                    exclusions=[{"Sq": [1.0, 4.0]}],
                    sigma_score=1.35,
                    diff_patterns=[r"NUM_STAGES\s*=\s*2"],
                    support=[{"op_id": "gemm", "speedup_ratio": 1.35}],
                ),
                RuleEntry(
                    rule_id="KB-003",
                    key="bad_unroll",
                    guidance="Aggressively unroll scalar loops.",
                    platform="ascend",
                    bottleneck="gm_read_mte2",
                    status="candidate",
                    before_fingerprint={"bound_memory": 0.75, "pmu_memory": 0.75},
                    scope={"Sq": [1.0, 512.0]},
                    sigma_score=0.90,
                    diff_patterns=[r"FORCE_UNROLL"],
                    contradict=[{"op_id": "rmsnorm", "speedup_ratio": 0.85, "scope": {"Sq": [1.0, 64.0]}}],
                ),
                RuleEntry(
                    rule_id="KB-004",
                    key="retired_rule",
                    guidance="Obsolete rule.",
                    platform="ascend",
                    status="retired",
                    before_fingerprint={"bound_memory": 0.75, "pmu_memory": 0.80},
                    sigma_score=0.50,
                ),
            ],
        )

    def test_rule_store_retrieval_exclusions_and_persistence(self) -> None:
        store = self._build_store()
        query_fp = {"bound_memory": 0.72, "pmu_compute": 0.84, "pmu_memory": 0.32}
        res = store.retrieve(
            query_fp,
            platform="ascend",
            shape_ranges={"Sq": [1.0, 4.0]},
            bottleneck="vector_compute",
            top_k=3,
            in_run_regressed_ids={"KB-003"},
        )
        self.assertEqual([e.rule_id for e in res.selected], ["KB-001"])
        self.assertEqual(res.skipped["KB-002"], "excluded_shape_region")
        self.assertEqual(res.skipped["KB-003"], "in_run_regression")
        self.assertEqual(res.skipped["KB-004"], "retired")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kv.json"
            store.save(path)
            loaded = RuleStore.load(path)
            self.assertEqual(loaded.digest(), store.digest())

    def test_dt_ledger_retraction_milestone_replay_and_bounded_context(self) -> None:
        ledger = ConditionLedger()
        u1 = ledger.record_failure(
            ["w1", "w2"], failure_kind="resource", error_summary="UB overflow: 224 KB > 192 KB",
            technique_tags=["double_buffer_tile"], step=1,
        )
        self.assertIsNotNone(u1.entry)
        self.assertEqual(u1.entry.kind, "hard_constraint")
        self.assertFalse(u1.repeat)

        # Duplicate failure increments repeat count
        u2 = ledger.record_failure(
            ["w1"], failure_kind="resource", error_summary="UB overflow: 256 KB > 192 KB",
            technique_tags=["double_buffer_tile"], step=2,
        )
        self.assertTrue(u2.repeat)
        self.assertEqual(u2.count, 2)

        # Soft negative_result can be retracted by a later verified improvement, while hard_constraint stays pinned!
        neg = ledger.record_regression(["w1", "w2"], technique_tags=["online_softmax_fusion"], ratio=0.92, step=3)
        self.assertIsNotNone(neg)
        retracted = ledger.record_improvement(["w1", "w2"], technique_tags=["online_softmax_fusion", "double_buffer_tile"], step=4)
        self.assertEqual([e.entry_id for e in retracted], [neg.entry_id])
        active_kinds = {e.kind for e in ledger.applicable(["w1", "w2"])}
        self.assertEqual(active_kinds, {"hard_constraint"})

        # Milestone Replay rewinds broken code cleanly while keeping D_t intact
        mgr = MilestoneReplayManager()
        clean_src = {"kernel.py": "def kernel(): return 1\n"}
        anchor = mgr.commit_anchor("B1", step=0, sources=clean_src, latencies={"w1": 0.5}, geomean=1.2, arch_tag="v0")
        should_rb, reason = mgr.should_replay(failure_kind="resource")
        self.assertTrue(should_rb)
        restored, restored_anchor = mgr.replay("B1", step=2, reason=reason, ledger=ledger)
        self.assertEqual(restored_anchor.anchor_id, anchor.anchor_id)
        self.assertEqual(sources_digest(restored), anchor.sha256)
        self.assertEqual(len(ledger.applicable(["w1"])), 1)

        # Bounded working context C_t trims low-priority sections under tight max_chars, NEVER dropping pinned hard D_t
        builder = WorkingContextBuilder(max_chars=600)
        ctx = builder.build(
            op_id="gqa",
            bucket_id="B1",
            platform="ascend",
            workload_ids=["w1", "w2"],
            bucket_fingerprint={"dominant_bottleneck": "vector_compute", "vector": {"pmu_compute": 0.85}},
            ledger=ledger,
            retrieved_rules=self._build_store().entries[:2],
            anchor=anchor,
            tried_arch_tags=["a1", "a2", "a3", "a4", "a5"],
            kb_version=0,
        )
        self.assertLessEqual(ctx.total_chars, 600)
        self.assertIn("UB overflow", ctx.rendered)
        self.assertGreater(len(ctx.dropped_sections), 0)

    def test_code_diff_verified_four_way_curation(self) -> None:
        store = self._build_store()

        # Coincidental speedup citing KB-001 WITHOUT actually changing code to adopt fused_online_softmax
        fake_check = verify_code_diff_adoption(
            "x = 1\n", "x = 2  # unrelated tweak\n", store.get("KB-001"),
        )
        self.assertFalse(fake_check.adopted)

        real_check = verify_code_diff_adoption(
            "def f(): return slow_softmax()\n",
            "def f(): return fused_online_softmax()\n",
            store.get("KB-001"),
        )
        self.assertTrue(real_check.adopted)

        records = [
            # 1. Unverified citation (MUST be rejected, not credit KB-001)
            ExecutionRecord(
                record_id="r_fake",
                op_id="fake_op",
                platform="ascend",
                before_source="x = 1\n",
                after_source="x = 2\n",
                before_fingerprint={"pmu_compute": 0.8},
                after_fingerprint={"pmu_compute": 0.6},
                speedup_ratio=1.90,
                passed=True,
                cited_rule_ids=("KB-001",),
            ),
            # 2. Strengthen KB-001 on second independent operator -> promotes candidate -> supported
            ExecutionRecord(
                record_id="r_strengthen",
                op_id="gqa",
                platform="ascend",
                before_source="def f(): return slow_softmax()\n",
                after_source="def f(): return fused_online_softmax()\n",
                before_fingerprint={"bound_memory": 0.72, "pmu_compute": 0.88},
                after_fingerprint={"bound_memory": 0.72, "pmu_compute": 0.50},
                speedup_ratio=1.60,
                passed=True,
                scope={"Sq": [1.0, 256.0]},
                cited_rule_ids=("KB-001",),
            ),
            # 3. Narrow KB-002 on failing mid-range shape (Sq in [8, 32])
            ExecutionRecord(
                record_id="r_narrow",
                op_id="gqa",
                platform="ascend",
                before_source="NUM_STAGES = 1\n",
                after_source="NUM_STAGES = 2\n",
                before_fingerprint={"bound_memory": 0.75, "pmu_memory": 0.80},
                after_fingerprint={"bound_memory": 0.75, "pmu_memory": 0.80},
                speedup_ratio=0.75,
                passed=False,
                scope={"Sq": [8.0, 32.0]},
                cited_rule_ids=("KB-002",),
            ),
            # 4. Retire KB-003 via second verified regression
            ExecutionRecord(
                record_id="r_retire",
                op_id="gqa",
                platform="ascend",
                before_source="loop()\n",
                after_source="FORCE_UNROLL = True\nloop()\n",
                before_fingerprint={"bound_memory": 0.75, "pmu_memory": 0.75},
                after_fingerprint={"bound_memory": 0.75, "pmu_memory": 0.78},
                speedup_ratio=0.82,
                passed=True,
                scope={"Sq": [64.0, 256.0]},
                cited_rule_ids=("KB-003",),
            ),
            # 5. Add brand-new verified rule
            ExecutionRecord(
                record_id="r_add",
                op_id="gqa",
                platform="ascend",
                before_source="pack = False\n",
                after_source="pack = True  # head_group_pack\n",
                before_fingerprint={"control_pressure": 0.85},
                after_fingerprint={"control_pressure": 0.20},
                speedup_ratio=1.50,
                passed=True,
                scope={"Sq": [1.0, 4.0]},
                technique_tags=("head_group_pack",),
                bottleneck="launch",
            ),
        ]

        next_store, report = curate_knowledge_base(store, records, min_support_ops=2)
        self.assertEqual(next_store.version, 1)
        self.assertEqual(len(report.unverified_citations), 1)
        self.assertEqual(report.unverified_citations[0]["record_id"], "r_fake")
        self.assertIn("KB-001", report.strengthened)
        self.assertEqual(next_store.get("KB-001").status, "supported")
        self.assertNotIn("fake_op", next_store.get("KB-001").support_ops())
        self.assertIn("KB-002", report.narrowed)
        self.assertTrue(next_store.get("KB-002").is_excluded_for({"Sq": [8.0, 32.0]}))
        self.assertIn("KB-003", report.retired)
        self.assertEqual(next_store.get("KB-003").status, "retired")
        self.assertEqual(len(report.added), 1)

    def test_knowledge_bridge_integration(self) -> None:
        # Import mechanisms_bridge directly via file spec so zero optional deps (PyYAML) are needed offline
        import importlib.util

        bridge_path = KNOWLEDGE_SRC / "kernelcat_knowledge" / "mechanisms_bridge.py"
        spec = importlib.util.spec_from_file_location("mechanisms_bridge_test", bridge_path)
        assert spec and spec.loader
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)

        cards = [
            {
                "entry_id": "W-1",
                "key": "vector_fusion",
                "statement": "Fuse vector reductions.",
                "platform": "ascend",
                "bottleneck": "vector_compute",
                "before_fingerprint": {"pmu_compute": 0.85, "bound_memory": 0.70},
                "sigma_score": 1.45,
                "diff_patterns": [r"fuse_vec"],
            }
        ]
        ranked = bridge.rank_wiki_cards_by_fingerprint(
            cards, {"pmu_compute": 0.82, "bound_memory": 0.68}, platform="ascend", bottleneck="vector_compute",
        )
        self.assertEqual(len(ranked["selected"]), 1)
        self.assertEqual(ranked["selected"][0]["rule_id"], "W-1")

        curated, report = bridge.curate_wiki_cards_from_records(
            cards,
            [
                {
                    "record_id": "r1",
                    "op_id": "gqa",
                    "platform": "ascend",
                    "before_source": "a = 1\n",
                    "after_source": "a = fuse_vec(1)\n",
                    "before_fingerprint": {"pmu_compute": 0.85},
                    "after_fingerprint": {"pmu_compute": 0.55},
                    "speedup_ratio": 1.35,
                    "passed": True,
                    "cited_rule_ids": ["W-1"],
                }
            ],
            min_support_ops=1,
        )
        self.assertEqual(curated["version"], 1)
        self.assertIn("W-1", report["strengthened"])


if __name__ == "__main__":
    unittest.main()
