"""CLI entrypoint for KernelBridge core mechanisms (`./kernelagent workflow ...`)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

if __name__ == "__main__" and (__package__ is None or __package__ == ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kernelbridge_core.context import ConditionLedger, RuleStore, WorkingContextBuilder
from kernelbridge_core.curation import ExecutionRecord, curate_knowledge_base
from kernelbridge_core.demo_gqa import format_demo_report, run_gqa_demo
from kernelbridge_core.fingerprint import (
    FINGERPRINT_VECTOR_MODES,
    aggregate_bucket_fingerprint,
    build_static_fingerprint,
    fingerprint_similarity,
    update_fingerprint_eval,
    update_fingerprint_profile,
)
from kernelbridge_core.hardware import HARDWARE_PRESETS, resolve_hardware
from kernelbridge_core.router import fit_route_table
from kernelbridge_core.search import (
    WorkloadSpec,
    detect_optimization_conflict,
    partition_workloads,
)


def _read_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _cmd_fingerprint(args: argparse.Namespace) -> int:
    hw = resolve_hardware(args.hardware)
    raw = _read_json(args.input)
    items = raw if isinstance(raw, list) else raw.get("workloads", [raw])
    fps = {}
    for idx, item in enumerate(items):
        wid = str(item.get("workload_id") or item.get("id") or f"w_{idx}")
        fp = build_static_fingerprint(
            wid,
            item.get("shape") or item,
            hw,
            flops=item.get("flops"),
            bytes_moved=item.get("bytes_moved"),
            sol_override_ms=item.get("sol_latency_ms"),
        )
        if item.get("latency_ms") is not None and item.get("ref_latency_ms") is not None:
            fp = update_fingerprint_eval(
                fp,
                ref_ms=float(item["ref_latency_ms"]),
                latency_ms=float(item["latency_ms"]),
                passed=bool(item.get("passed", True)),
                candidate_sha256=item.get("candidate_sha256"),
            )
        if isinstance(item.get("profile"), dict):
            fp = update_fingerprint_profile(fp, item["profile"], candidate_sha256=item.get("candidate_sha256"))
        fps[wid] = fp

    summary = aggregate_bucket_fingerprint(fps, sorted(fps))
    out: dict[str, Any] = {
        "hardware": hw.to_dict(),
        "vector_mode": args.vector_mode,
        "workloads": {
            wid: {
                "fingerprint": fp.to_dict(),
                "vector": fp.to_vector(include_runtime=True, vector_mode=args.vector_mode),
            }
            for wid, fp in fps.items()
        },
        "aggregate": summary,
    }
    if args.compare:
        other = _read_json(args.compare)
        other_vec = other.get("vector") if isinstance(other, dict) and "vector" in other else other
        out["similarity_to_compare"] = fingerprint_similarity(
            summary["vector"],
            other_vec,
            vector_mode=args.vector_mode,
            query_coverage=summary["axis_coverage"],
            workload_count=summary["workload_count"],
        )
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_partition(args: argparse.Namespace) -> int:
    hw = resolve_hardware(args.hardware)
    raw = _read_json(args.input)
    wl_rows = raw["workloads"] if isinstance(raw, dict) else raw
    workloads = [WorkloadSpec.from_dict(r) for r in wl_rows]
    buckets, fps = partition_workloads(
        workloads,
        hw,
        max_buckets=args.max_buckets,
        min_bucket_size=args.min_bucket_size,
    )
    shapes = {w.workload_id: w.shape for w in workloads}
    refs = {w.workload_id: w.ref_latency_ms for w in workloads}
    labels = {wid: b.bucket_id for b in buckets for wid in b.workload_ids}
    route_table, route_conflicts = fit_route_table(shapes, labels, default=args.fallback)
    out: dict[str, Any] = {
        "hardware": hw.to_dict(),
        "buckets": [b.to_dict() for b in buckets],
        "route_table": route_table.to_dict(),
        "route_conflicts": route_conflicts,
    }
    if isinstance(raw, dict) and isinstance(raw.get("candidates"), list) and len(raw["candidates"]) >= 2:
        conflict = detect_optimization_conflict(
            [w.workload_id for w in workloads],
            shapes,
            refs,
            raw["candidates"],
            fingerprints=fps,
        )
        out["conflict_split"] = conflict.to_dict() if conflict is not None else None
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    store = RuleStore.load(args.store)
    query_raw = _read_json(args.query)
    vec = query_raw.get("vector") if isinstance(query_raw, dict) and "vector" in query_raw else query_raw
    retrieval = store.retrieve(
        vec,
        platform=args.platform,
        shape_ranges=query_raw.get("shape_ranges") if isinstance(query_raw, dict) else None,
        bottleneck=args.bottleneck,
        top_k=args.top_k,
        vector_mode=args.vector_mode,
    )
    builder = WorkingContextBuilder(max_chars=args.max_chars)
    ctx = builder.build(
        op_id=args.op_id,
        bucket_id=args.bucket_id,
        platform=args.platform,
        workload_ids=query_raw.get("workload_ids", ["w0"]) if isinstance(query_raw, dict) else ["w0"],
        bucket_fingerprint={"vector": vec, "dominant_bottleneck": args.bottleneck, "bottleneck_source": "cli"},
        ledger=ConditionLedger(),
        retrieved_rules=retrieval.selected,
        kb_version=store.version,
    )
    if args.json:
        print(json.dumps({"retrieval": retrieval.to_dict(), "context": ctx.to_dict()}, indent=2, ensure_ascii=False))
    else:
        print(ctx.rendered)
    return 0


def _cmd_curate(args: argparse.Namespace) -> int:
    store = RuleStore.load(args.store)
    raw = _read_json(args.records)
    rec_rows = raw["records"] if isinstance(raw, dict) else raw
    records = [ExecutionRecord.from_dict(r) for r in rec_rows]
    next_store, report = curate_knowledge_base(store, records, min_support_ops=args.min_support_ops)
    if args.output:
        next_store.save(args.output)
    print(json.dumps({"report": report.to_dict(), "next_store_version": next_store.version}, indent=2, ensure_ascii=False))
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    result = run_gqa_demo()
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(format_demo_report(result))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kernelagent workflow",
        description="KernelBridge Roofline-guided parallel search, performance fingerprinting, and evolving context CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_fp = sub.add_parser("fingerprint", help="Compute 6D static + PMU runtime performance fingerprints")
    p_fp.add_argument("--input", required=True, help="Path to workload(s) JSON file")
    p_fp.add_argument("--hardware", default="ascend_910c", help=f"Hardware preset ({', '.join(sorted(HARDWARE_PRESETS))})")
    p_fp.add_argument("--vector-mode", default="coverage_weighted", choices=sorted(FINGERPRINT_VECTOR_MODES))
    p_fp.add_argument("--compare", help="Optional reference fingerprint JSON to compute Eq. 11 similarity")
    p_fp.set_defaults(func=_cmd_fingerprint)

    p_part = sub.add_parser("partition", help="Run Roofline + fingerprint bucketing, conflict split, and route synthesis")
    p_part.add_argument("--input", required=True, help="Path to workloads (and optional candidates) JSON file")
    p_part.add_argument("--hardware", default="ascend_910c")
    p_part.add_argument("--max-buckets", type=int, default=4)
    p_part.add_argument("--min-bucket-size", type=int, default=1)
    p_part.add_argument("--fallback", default="p_fb")
    p_part.set_defaults(func=_cmd_partition)

    p_ctx = sub.add_parser("context", help="Retrieve fingerprint-matched rules from K_v and rebuild bounded C_t")
    p_ctx.add_argument("--store", required=True, help="Path to RuleStore K_v JSON")
    p_ctx.add_argument("--query", required=True, help="Path to query fingerprint JSON")
    p_ctx.add_argument("--op-id", default="custom_op")
    p_ctx.add_argument("--bucket-id", default="B1")
    p_ctx.add_argument("--platform", default="any")
    p_ctx.add_argument("--bottleneck", default="unknown")
    p_ctx.add_argument("--top-k", type=int, default=5)
    p_ctx.add_argument("--vector-mode", default="coverage_weighted", choices=sorted(FINGERPRINT_VECTOR_MODES))
    p_ctx.add_argument("--max-chars", type=int, default=8000)
    p_ctx.add_argument("--json", action="store_true")
    p_ctx.set_defaults(func=_cmd_context)

    p_cur = sub.add_parser("curate", help="Run code-diff verified offline curation (K_v -> K_{v+1})")
    p_cur.add_argument("--store", required=True, help="Input RuleStore K_v JSON")
    p_cur.add_argument("--records", required=True, help="Execution records JSON")
    p_cur.add_argument("--output", help="Optional output path for K_{v+1} JSON")
    p_cur.add_argument("--min-support-ops", type=int, default=2)
    p_cur.set_defaults(func=_cmd_curate)

    p_demo = sub.add_parser("demo", help="Run the offline 20-workload GQA Divide->Conquer->Combine & Context Evolution demo")
    p_demo.add_argument("--json", action="store_true", help="Emit full structured JSON report")
    p_demo.set_defaults(func=_cmd_demo)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
