"""Unified performance fingerprinting (phi_w and phi_p), PMU mapping, and Eq. 11 similarity."""
from __future__ import annotations

import csv
import io
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator, Mapping, NamedTuple, Sequence

from kernelbridge_core.hardware import HardwareSpec, roofline_lower_bound

_TAG_PATTERN = re.compile(r"[^a-z0-9_]+")

_DTYPE_BYTES: dict[str, int] = {
    "fp8": 1,
    "float8": 1,
    "int8": 1,
    "uint8": 1,
    "fp16": 2,
    "float16": 2,
    "half": 2,
    "bf16": 2,
    "bfloat16": 2,
    "int16": 2,
    "fp32": 4,
    "float32": 4,
    "float": 4,
    "int32": 4,
    "fp64": 8,
    "float64": 8,
    "int64": 8,
}

_LOW_PRECISION_DTYPES = frozenset(
    {"fp8", "float8", "int8", "uint8", "fp16", "float16", "half", "bf16", "bfloat16"}
)
_HIGH_PRECISION_DTYPES = frozenset({"fp32", "float32", "float", "fp64", "float64"})

FP_BOUNDS_KEYS: frozenset[str] = frozenset({"bound_compute", "bound_memory"})
FP_CONSTRAINTS_KEYS: frozenset[str] = frozenset(
    {"onchip_pressure", "alignment_pressure", "control_pressure", "precision_pressure"}
)
FP_PROGRESS_KEYS: frozenset[str] = frozenset({"log_speedup", "sol_gap"})
FP_RUNTIME_KEYS: frozenset[str] = frozenset(
    {"pmu_stall", "pmu_compute", "pmu_memory", "pmu_onchip", "pmu_control"}
)
FP_STATIC_KEYS: frozenset[str] = FP_BOUNDS_KEYS | FP_CONSTRAINTS_KEYS
FP_LOGICAL_11D_KEYS: frozenset[str] = FP_STATIC_KEYS | FP_RUNTIME_KEYS
FP_LOGICAL_13D_KEYS: frozenset[str] = FP_LOGICAL_11D_KEYS | FP_PROGRESS_KEYS

FINGERPRINT_VECTOR_MODES: frozenset[str] = frozenset(
    {
        "full",
        "coverage_weighted",
        "no_progress",
        "logical_13d",
        "logical_11d",
        "wo_bounds_9d",
        "wo_constraints_7d",
        "static_6d",
        "runtime_5d",
        "raw_pmu",
        "static_raw_pmu",
    }
)

PRESSURE_AXES: tuple[str, ...] = (
    "onchip_pressure",
    "bound_memory",
    "bound_compute",
    "control_pressure",
    "alignment_pressure",
)

_ALIGN_DIMS = frozenset(
    {
        "k", "n", "m", "d", "dh", "dk", "dv", "head_dim", "head_size", "hidden_size",
        "cols", "dim", "dnope", "d_nope", "drope", "d_rope",
        "head_dim_ckv", "head_dim_kpe", "qk_dim", "vo_dim", "intermediate_size",
    }
)
_PARALLEL_DIMS = frozenset(
    {
        "b", "batch", "batch_size", "hq", "h_q", "num_heads", "head_num", "nq",
        "m", "rows", "sq", "s_q", "seq_len", "tq", "bh", "sb",
        "num_tokens", "num_qo_heads", "num_kv_heads", "num_q_heads", "num_v_heads", "num_local_experts",
    }
)

BOTTLENECK_GROUPS: dict[str, str] = {
    "compute": "compute",
    "cube_compute": "compute",
    "vector_compute": "compute",
    "compute_cube_bound": "compute",
    "compute_vec_bound": "compute",
    "cuda_tensor_compute": "compute",
    "memory": "memory",
    "gm_read_mte2": "memory",
    "gm_write_mte3": "memory",
    "memory_mte2_bound": "memory",
    "memory_mte3_bound": "memory",
    "cuda_dram_bandwidth": "memory",
    "cuda_decode_latency": "memory",
    "mte1_l1_l0_bound": "onchip",
    "mte1_bound": "onchip",
    "mte1_l1_to_l0": "onchip",
    "fixpipe_bound": "onchip",
    "fixpipe_writeback": "onchip",
    "launch": "control",
    "ub_or_launch_stall": "control",
    "scalar_overhead": "control",
    "scalar_bound": "control",
    "core_starvation": "control",
    "dual_saturated": "mixed",
    "balanced": "mixed",
    "balanced_or_mixed": "mixed",
    "mixed": "mixed",
    "unknown": "unknown",
}

NCU_METRICS: tuple[str, ...] = (
    "gpu__time_duration.sum",
    "sm__throughput.avg.pct_of_peak_sustained_elapsed",
    "dram__throughput.avg.pct_of_peak_sustained_elapsed",
)


def normalize_tag(value: Any) -> str:
    return _TAG_PATTERN.sub("_", str(value).strip().lower()).strip("_")[:48]


def _finite_pos(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) and out > 0.0 else None


def _finite_nonneg(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) and out >= 0.0 else None


def _norm_ratio(value: Any) -> float | None:
    num = _finite_nonneg(value)
    if num is None or num > 100.0:
        return None
    return num / 100.0 if num > 1.0 else num


def canonical_pipe_key(raw_key: str) -> str:
    low = str(raw_key).strip().lower()
    if "mte2" in low:
        return "pipe_mte2"
    if "mte3" in low:
        return "pipe_mte3"
    if "mte1" in low:
        return "pipe_mte1"
    if "mac" in low or "cube" in low:
        return "pipe_mac"
    if "vec" in low:
        return "pipe_vec"
    if "scalar" in low:
        return "pipe_scalar"
    if "fixpipe" in low or "fix_pipe" in low:
        return "pipe_fixpipe"
    if "sm__" in low or low in {"sm_pct", "pipe_sm"}:
        return "pipe_sm"
    if "dram__" in low or low in {"dram_pct", "pipe_dram"}:
        return "pipe_dram"
    if "stall" in low or "conflict" in low:
        return "pipe_stall"
    norm = normalize_tag(low)
    return f"pipe_{norm}" if norm else ""


class RowGeometry(NamedTuple):
    rows: int
    width: int


def output_geometry(shape: Mapping[str, Any]) -> RowGeometry | None:
    """Infer logical output rows from visible shape dimensions without conflating KV length."""
    d = {
        k.lower(): int(v)
        for k, v in shape.items()
        if isinstance(k, str)
        and isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(v)
        and v > 0
        and int(v) == v
    }
    b = d.get("batch_size", d.get("batch", d.get("b")))
    h = d.get("num_qo_heads", d.get("nq", d.get("hq", d.get("num_heads"))))
    if h:
        width = d.get("vo_dim") or d.get("head_dim") or d.get("d") or d.get("head_dim_ckv")
        q = d.get("query_len") or d.get("sq") or d.get("s_q")
        if not q:
            if "page_size" in d and "seq_len" in d:
                q = 1
            elif "qk_dim" in d and "vo_dim" in d:
                q = d.get("seq_len")
        tokens = d.get("num_tokens") or (b * q if b and q else None)
        if tokens and width:
            return RowGeometry(tokens * h, width)
    if b and {"num_v_heads", "num_q_heads", "num_k_heads", "head_size"} <= d.keys():
        return RowGeometry(b * d.get("seq_len", 1) * d["num_v_heads"], d["head_size"])
    if {"num_local_experts", "top_k", "hidden_size"} <= d.keys():
        tokens = d.get("num_tokens") or (b or 1) * d.get("seq_len", 0)
        if tokens:
            return RowGeometry(tokens, d["hidden_size"])
    return None


def _extract_dtype(shape: Mapping[str, Any]) -> str:
    for key in ("dtype", "data_type", "input_dtype", "q_dtype"):
        val = shape.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _extract_layout(shape: Mapping[str, Any]) -> str:
    for key in ("layout", "input_layout", "inputLayout"):
        val = shape.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().upper()
    return ""


def _estimate_working_set_bytes(shape: Mapping[str, Any], bytes_moved: float | None, dtype: str) -> float | None:
    for key, mult in (("tile_bytes", 1.0), ("reg_fp32_bytes", 1.0), ("reg_fp32_kb", 1024.0), ("state_kb", 1024.0)):
        val = _finite_pos(shape.get(key))
        if val is not None:
            return val * mult
    elem_bytes = float(_DTYPE_BYTES.get(dtype, 2))
    lower_nums = {
        k.lower(): float(v)
        for k, v in shape.items()
        if isinstance(k, str) and _finite_pos(v) is not None
    }
    sq = lower_nums.get("sq", lower_nums.get("s_q", lower_nums.get("query_len", lower_nums.get("seq_len"))))
    sk = lower_nums.get("sk", lower_nums.get("skv", lower_nums.get("s_kv", lower_nums.get("kv_len", sq))))
    d = lower_nums.get("d", lower_nums.get("dh", lower_nums.get("head_dim", lower_nums.get("head_size"))))
    if sq is not None and sk is not None and d is not None:
        # Per-head tile working set proxy: Q tile (min(Sq, 64) x D) + K/V tiles (min(Sk, 128) x D * 2)
        # + fp32 softmax score tile (min(Sq, 64) x min(Sk, 128))
        q_tile = min(sq, 64.0)
        kv_tile = min(sk, 128.0)
        return (q_tile * d + 2.0 * kv_tile * d) * elem_bytes + q_tile * kv_tile * 4.0
    if {"m", "n", "k"} <= set(lower_nums):
        tile_m = min(lower_nums["m"], 128.0)
        tile_n = min(lower_nums["n"], 128.0)
        tile_k = min(lower_nums["k"], 64.0)
        return (tile_m * tile_k + tile_k * tile_n) * elem_bytes + tile_m * tile_n * 4.0
    if bytes_moved is not None:
        return bytes_moved
    numel = _finite_pos(shape.get("numel")) or _finite_pos(shape.get("elems"))
    if numel is not None:
        return numel * elem_bytes
    return None


def _estimate_alignment_pressure(shape: Mapping[str, Any], align_elems: int = 16) -> float | None:
    checked = 0
    unaligned = 0
    for k, v in shape.items():
        if k.lower() not in _ALIGN_DIMS:
            continue
        num = _finite_pos(v)
        if num is None:
            continue
        checked += 1
        ival = int(round(num))
        if abs(num - ival) > 1e-6 or ival % align_elems != 0:
            unaligned += 1
    if checked == 0:
        return None
    return round(float(unaligned) / float(checked), 4)


def _estimate_parallelism_pressure(shape: Mapping[str, Any], num_cores: float | None) -> float | None:
    if num_cores is None or num_cores <= 0.0:
        return None
    geometry = output_geometry(shape)
    if geometry is not None:
        return round(min(1.0, num_cores / max(1.0, float(geometry.rows))), 4)
    units = 1.0
    found = False
    for k, v in shape.items():
        if k.lower() not in _PARALLEL_DIMS:
            continue
        num = _finite_pos(v)
        if num is not None:
            units *= num
            found = True
    if not found:
        numel = _finite_pos(shape.get("numel")) or _finite_pos(shape.get("elems"))
        width = _finite_pos(shape.get("D")) or _finite_pos(shape.get("d")) or _finite_pos(shape.get("head_dim"))
        if numel is not None and width is not None:
            units = max(1.0, numel / width)
            found = True
    if not found:
        return None
    return round(min(1.0, num_cores / max(1.0, units)), 4)


def filter_fingerprint_vector(vec: Mapping[str, float], vector_mode: str = "full") -> dict[str, float]:
    """Project a fingerprint vector onto an ablation view while preserving masked unobserved axes."""
    mode = str(vector_mode or "full").strip().lower()
    if mode not in FINGERPRINT_VECTOR_MODES:
        raise ValueError(f"Unsupported fingerprint_vector_mode: {vector_mode}")
    out: dict[str, float] = {}
    for k, v in vec.items():
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            continue
        fv = float(v)
        if not math.isfinite(fv):
            continue
        if mode == "full":
            keep = True
        elif mode == "no_progress":
            keep = k not in FP_PROGRESS_KEYS
        elif mode in {"logical_13d", "coverage_weighted"}:
            keep = k in FP_LOGICAL_13D_KEYS
        elif mode == "logical_11d":
            keep = k in FP_LOGICAL_11D_KEYS
        elif mode == "wo_bounds_9d":
            keep = k in (FP_CONSTRAINTS_KEYS | FP_RUNTIME_KEYS)
        elif mode == "wo_constraints_7d":
            keep = k in (FP_BOUNDS_KEYS | FP_RUNTIME_KEYS)
        elif mode == "static_6d":
            keep = k in FP_STATIC_KEYS
        elif mode == "runtime_5d":
            keep = k in FP_RUNTIME_KEYS
        elif mode == "raw_pmu":
            keep = k.startswith("pipe_")
        else:  # static_raw_pmu
            keep = k in FP_STATIC_KEYS or k.startswith("pipe_")
        if keep:
            out[k] = fv
    return out


@dataclass
class PerformanceBounds:
    sol_ms: float | None = None
    sol_source: str | None = None
    arithmetic_intensity: float | None = None
    ridge_point: float | None = None
    compute_share: float | None = None
    memory_share: float | None = None
    theoretical_bottleneck: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PerformanceBounds:
        return cls(
            sol_ms=_finite_pos(data.get("sol_ms")),
            sol_source=str(data["sol_source"]) if data.get("sol_source") else None,
            arithmetic_intensity=_finite_pos(data.get("arithmetic_intensity")),
            ridge_point=_finite_pos(data.get("ridge_point")),
            compute_share=_finite_nonneg(data.get("compute_share")),
            memory_share=_finite_nonneg(data.get("memory_share")),
            theoretical_bottleneck=str(data.get("theoretical_bottleneck") or "unknown"),
        )


@dataclass
class WorkloadConstraints:
    working_set_bytes: float | None = None
    onchip_capacity_bytes: float | None = None
    capacity_pressure: float | None = None
    fits_onchip: bool | None = None
    alignment_pressure: float | None = None
    parallelism_pressure: float | None = None
    precision_sensitive: bool | None = None
    dtype: str = ""
    layout: str = ""
    kernel_design: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkloadConstraints:
        fits_raw = data.get("fits_onchip")
        prec_raw = data.get("precision_sensitive")
        return cls(
            working_set_bytes=_finite_pos(data.get("working_set_bytes")),
            onchip_capacity_bytes=_finite_pos(data.get("onchip_capacity_bytes")),
            capacity_pressure=_finite_nonneg(data.get("capacity_pressure")),
            fits_onchip=bool(fits_raw) if isinstance(fits_raw, bool) else None,
            alignment_pressure=_finite_nonneg(data.get("alignment_pressure")),
            parallelism_pressure=_finite_nonneg(data.get("parallelism_pressure")),
            precision_sensitive=bool(prec_raw) if isinstance(prec_raw, bool) else None,
            dtype=str(data.get("dtype") or ""),
            layout=str(data.get("layout") or ""),
            kernel_design=dict(data.get("kernel_design") or {}),
        )


@dataclass
class RuntimeFeedback:
    latency_ms: float | None = None
    speedup: float | None = None
    log_speedup: float | None = None
    sol_efficiency: float | None = None
    sol_gap: float | None = None
    pipe_ratios: dict[str, float] = field(default_factory=dict)
    dominant_bottleneck: str | None = None
    stall_ratio: float | None = None
    timing_authority: str = "unmeasured"
    candidate_sha256: str | None = None
    last_failure_kind: str | None = None
    failure_count: int = 0

    def has_eval(self) -> bool:
        return self.latency_ms is not None and self.speedup is not None

    def has_profile(self) -> bool:
        return bool(self.pipe_ratios) or (self.dominant_bottleneck not in (None, "", "empty_or_aicorenone"))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RuntimeFeedback:
        ratios_raw = data.get("pipe_ratios")
        ratios: dict[str, float] = {}
        if isinstance(ratios_raw, Mapping):
            for k, v in ratios_raw.items():
                val = _norm_ratio(v)
                if val is not None:
                    ratios[str(k)] = round(val, 6)
        log_sp = data.get("log_speedup")
        log_sp_val = (
            float(log_sp)
            if isinstance(log_sp, (int, float)) and not isinstance(log_sp, bool) and math.isfinite(float(log_sp))
            else None
        )
        return cls(
            latency_ms=_finite_pos(data.get("latency_ms")),
            speedup=_finite_pos(data.get("speedup")),
            log_speedup=log_sp_val,
            sol_efficiency=_finite_nonneg(data.get("sol_efficiency")),
            sol_gap=_finite_nonneg(data.get("sol_gap")),
            pipe_ratios=ratios,
            dominant_bottleneck=str(data["dominant_bottleneck"]) if data.get("dominant_bottleneck") else None,
            stall_ratio=_norm_ratio(data.get("stall_ratio")),
            timing_authority=str(data.get("timing_authority") or "unmeasured"),
            candidate_sha256=str(data["candidate_sha256"]) if data.get("candidate_sha256") else None,
            last_failure_kind=str(data["last_failure_kind"]) if data.get("last_failure_kind") else None,
            failure_count=int(data.get("failure_count") or 0),
        )


@dataclass
class PerformanceFingerprint:
    """Three-layer performance fingerprint phi_t(w) = [phi_w(w), h_H(tau, mu_H)]."""

    workload_id: str
    bounds: PerformanceBounds = field(default_factory=PerformanceBounds)
    constraints: WorkloadConstraints = field(default_factory=WorkloadConstraints)
    runtime: RuntimeFeedback = field(default_factory=RuntimeFeedback)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workload_id": self.workload_id,
            "bounds": self.bounds.to_dict(),
            "constraints": self.constraints.to_dict(),
            "runtime": self.runtime.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PerformanceFingerprint:
        return cls(
            workload_id=str(data.get("workload_id") or ""),
            bounds=PerformanceBounds.from_dict(data.get("bounds") or {}),
            constraints=WorkloadConstraints.from_dict(data.get("constraints") or {}),
            runtime=RuntimeFeedback.from_dict(data.get("runtime") or {}),
        )

    def to_vector(self, include_runtime: bool = True, vector_mode: str = "full") -> dict[str, float]:
        """Serialize observed dimensions only (unobserved axes are strictly masked/omitted)."""
        mode = str(vector_mode or "full").strip().lower()
        if mode not in FINGERPRINT_VECTOR_MODES:
            raise ValueError(f"Unsupported fingerprint_vector_mode: {vector_mode}")
        vec: dict[str, float] = {}
        # Layer 1: Physical Bounds (2D)
        if self.bounds.compute_share is not None:
            vec["bound_compute"] = round(float(self.bounds.compute_share), 6)
        if self.bounds.memory_share is not None:
            vec["bound_memory"] = round(float(self.bounds.memory_share), 6)
        # Layer 2: Hardware Constraints (4D)
        if self.constraints.capacity_pressure is not None:
            vec["onchip_pressure"] = round(math.tanh(math.log1p(max(0.0, self.constraints.capacity_pressure)) / 2.0), 6)
        if self.constraints.alignment_pressure is not None:
            vec["alignment_pressure"] = round(float(self.constraints.alignment_pressure), 6)
        if self.constraints.parallelism_pressure is not None:
            vec["control_pressure"] = round(float(self.constraints.parallelism_pressure), 6)
        if self.constraints.precision_sensitive is not None:
            vec["precision_pressure"] = 1.0 if self.constraints.precision_sensitive else 0.0
        if not include_runtime:
            return vec if mode == "full" else filter_fingerprint_vector(vec, mode)
        # Layer 3: Runtime & PMU (progressive; unobserved dimensions omitted)
        if self.runtime.log_speedup is not None and math.isfinite(self.runtime.log_speedup):
            vec["log_speedup"] = round(float(self.runtime.log_speedup), 6)
        if self.runtime.sol_gap is not None and math.isfinite(self.runtime.sol_gap):
            vec["sol_gap"] = round(float(self.runtime.sol_gap), 6)
        if self.runtime.stall_ratio is not None and math.isfinite(self.runtime.stall_ratio):
            vec["pmu_stall"] = round(float(self.runtime.stall_ratio), 6)
        canonical_pipes: dict[str, float] = {}
        for raw_k, raw_v in self.runtime.pipe_ratios.items():
            val = _norm_ratio(raw_v)
            if val is None:
                continue
            ckey = canonical_pipe_key(raw_k)
            if ckey:
                canonical_pipes[ckey] = max(canonical_pipes.get(ckey, 0.0), round(val, 6))
        vec.update(canonical_pipes)
        comp_vals = [canonical_pipes[k] for k in ("pipe_mac", "pipe_vec", "pipe_sm") if k in canonical_pipes]
        mem_vals = [canonical_pipes[k] for k in ("pipe_mte2", "pipe_mte3", "pipe_dram") if k in canonical_pipes]
        onchip_vals = [canonical_pipes[k] for k in ("pipe_mte1", "pipe_fixpipe") if k in canonical_pipes]
        ctrl_vals = [canonical_pipes[k] for k in ("pipe_scalar", "pipe_stall") if k in canonical_pipes]
        if comp_vals:
            vec["pmu_compute"] = round(max(comp_vals), 6)
        if mem_vals:
            vec["pmu_memory"] = round(max(mem_vals), 6)
        if onchip_vals:
            vec["pmu_onchip"] = round(max(onchip_vals), 6)
        if ctrl_vals:
            vec["pmu_control"] = round(max(ctrl_vals), 6)
        return vec if mode == "full" else filter_fingerprint_vector(vec, mode)


def build_static_fingerprint(
    workload_id: str,
    shape: Mapping[str, Any],
    hardware: HardwareSpec,
    *,
    flops: float | None = None,
    bytes_moved: float | None = None,
    sol_override_ms: float | None = None,
) -> PerformanceFingerprint:
    """Compute the 6D static workload fingerprint phi_w(w) without executing any kernel."""
    rf = roofline_lower_bound(hardware, flops=flops, bytes_moved=bytes_moved, sol_override_ms=sol_override_ms)
    compute_share: float | None = None
    memory_share: float | None = None
    if rf.arithmetic_intensity is not None and rf.ridge_point > 0.0:
        compute_share = round(rf.arithmetic_intensity / (rf.arithmetic_intensity + rf.ridge_point), 6)
        memory_share = round(1.0 - compute_share, 6)

    bounds = PerformanceBounds(
        sol_ms=rf.lower_bound_ms,
        sol_source="override" if sol_override_ms is not None else ("roofline" if rf.lower_bound_ms is not None else None),
        arithmetic_intensity=rf.arithmetic_intensity,
        ridge_point=rf.ridge_point,
        compute_share=compute_share,
        memory_share=memory_share,
        theoretical_bottleneck=rf.regime,
    )
    dtype = _extract_dtype(shape)
    layout = _extract_layout(shape)
    ws_bytes = _estimate_working_set_bytes(shape, _finite_pos(bytes_moved), dtype)
    cap_pressure: float | None = None
    fits: bool | None = None
    if ws_bytes is not None:
        cap_pressure = round(ws_bytes / hardware.onchip_capacity_bytes, 6)
        fits = ws_bytes <= hardware.onchip_capacity_bytes
    prec: bool | None = None
    if dtype in _LOW_PRECISION_DTYPES:
        prec = True
    elif dtype in _HIGH_PRECISION_DTYPES:
        prec = False
    constraints = WorkloadConstraints(
        working_set_bytes=ws_bytes,
        onchip_capacity_bytes=hardware.onchip_capacity_bytes,
        capacity_pressure=cap_pressure,
        fits_onchip=fits,
        alignment_pressure=_estimate_alignment_pressure(shape, hardware.alignment_elems),
        parallelism_pressure=_estimate_parallelism_pressure(shape, float(hardware.num_cores)),
        precision_sensitive=prec,
        dtype=dtype,
        layout=layout,
    )
    return PerformanceFingerprint(
        workload_id=workload_id,
        bounds=bounds,
        constraints=constraints,
        runtime=RuntimeFeedback(),
    )


def update_fingerprint_eval(
    fp: PerformanceFingerprint,
    *,
    ref_ms: float,
    latency_ms: float | None,
    passed: bool,
    candidate_sha256: str | None = None,
    failure_kind: str | None = None,
) -> PerformanceFingerprint:
    """Update Layer-3 cold-state timing without corrupting clean anchor state on failures."""
    rt = RuntimeFeedback.from_dict(fp.runtime.to_dict())
    lat = _finite_pos(latency_ms)
    ref = _finite_pos(ref_ms)
    if not passed or lat is None or ref is None:
        rt.failure_count += 1
        rt.last_failure_kind = str(failure_kind or "eval_failed")
        return PerformanceFingerprint(
            workload_id=fp.workload_id,
            bounds=PerformanceBounds.from_dict(fp.bounds.to_dict()),
            constraints=WorkloadConstraints.from_dict(fp.constraints.to_dict()),
            runtime=rt,
        )
    speedup = ref / lat
    if not candidate_sha256 or rt.candidate_sha256 != candidate_sha256:
        # Never inherit pipeline counters from an older binary.
        rt.pipe_ratios = {}
        rt.stall_ratio = None
        rt.dominant_bottleneck = None
    rt.latency_ms = round(lat, 6)
    rt.speedup = round(speedup, 6)
    rt.log_speedup = round(math.log(speedup), 6)
    if fp.bounds.sol_ms is not None and fp.bounds.sol_ms > 0.0:
        eff = min(1.0, fp.bounds.sol_ms / lat)
        rt.sol_efficiency = round(eff, 6)
        rt.sol_gap = round(max(0.0, 1.0 - eff), 6)
    rt.candidate_sha256 = str(candidate_sha256) if candidate_sha256 else None
    rt.last_failure_kind = None
    rt.timing_authority = "profiler_off_only"
    return PerformanceFingerprint(
        workload_id=fp.workload_id,
        bounds=PerformanceBounds.from_dict(fp.bounds.to_dict()),
        constraints=WorkloadConstraints.from_dict(fp.constraints.to_dict()),
        runtime=rt,
    )


def classify_msprof_bottleneck(
    pipe_ratios: Mapping[str, float],
    *,
    block_dim: int | None = None,
    target_cores: int = 20,
) -> dict[str, Any]:
    """Classify Ascend msprof pipe utilization into a structured bottleneck summary."""
    canon = {canonical_pipe_key(k): v for k, raw in pipe_ratios.items() if (v := _norm_ratio(raw)) is not None}
    fixpipe = canon.get("pipe_fixpipe", 0.0)
    mte1 = canon.get("pipe_mte1", 0.0)
    mte2 = canon.get("pipe_mte2", 0.0)
    mte3 = canon.get("pipe_mte3", 0.0)
    mac = canon.get("pipe_mac", 0.0)
    vec = canon.get("pipe_vec", 0.0)
    scalar = canon.get("pipe_scalar", 0.0)
    dual_saturated = mte2 >= 0.70 and max(mac, vec) >= 0.70
    core_starvation = block_dim is not None and 0 < int(block_dim) < int(target_cores)
    primary = "balanced"
    if core_starvation:
        primary = "core_starvation"
    elif dual_saturated:
        primary = "dual_saturated"
    elif fixpipe >= 0.65 and fixpipe >= max(mte2, mac, vec):
        primary = "fixpipe_bound"
    elif mte1 >= 0.65 and mte1 >= max(mte2, mac, vec):
        primary = "mte1_bound"
    elif mte2 >= 0.65 and mte2 >= max(mac, vec, mte3):
        primary = "memory_mte2_bound"
    elif mte3 >= 0.65 and mte3 >= max(mac, vec):
        primary = "memory_mte3_bound"
    elif mac >= 0.65 and mac >= vec:
        primary = "compute_cube_bound"
    elif vec >= 0.65:
        primary = "compute_vec_bound"
    elif scalar >= 0.55:
        primary = "scalar_bound"
    elif max((fixpipe, mte1, mte2, mte3, mac, vec, scalar), default=0.0) < 0.25:
        primary = "ub_or_launch_stall"
    return {
        "pipe_fixpipe": round(fixpipe, 4),
        "pipe_mte1": round(mte1, 4),
        "pipe_mte2": round(mte2, 4),
        "pipe_mte3": round(mte3, 4),
        "pipe_mac": round(mac, 4),
        "pipe_vec": round(vec, 4),
        "pipe_scalar": round(scalar, 4),
        "dual_saturated": dual_saturated,
        "core_starvation": core_starvation,
        "primary_bottleneck": primary,
    }


def _parse_csv_number(raw: str) -> float | None:
    try:
        val = float(raw.strip().replace(",", ""))
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def parse_msprof_csv(csv_text: str) -> Iterator[dict[str, Any]]:
    """Parse Ascend msprof op_summary CSV text into normalized profiler activity records."""
    reader = csv.DictReader(io.StringIO(csv_text))
    for record in reader:
        row = {k.strip(): v.strip() for k, v in record.items() if k and isinstance(v, str)}
        name = row.get("Op Name")
        duration = _parse_csv_number(row.get("Task Duration(us)", row.get("Task Duration (us)", "")))
        if not name or duration is None:
            continue
        ratios: dict[str, float] = {}
        for k, v in row.items():
            if k.lower().endswith("_ratio") or "stall" in k.lower():
                num = _parse_csv_number(v)
                if num is not None:
                    norm = _norm_ratio(num)
                    if norm is not None:
                        ratios[k] = round(norm, 6)
        bd_num = _parse_csv_number(row.get("Block Dim", ""))
        block_dim = int(bd_num) if bd_num is not None and bd_num > 0 else None
        signals = classify_msprof_bottleneck(ratios, block_dim=block_dim)
        yield {
            "platform": "ascend",
            "tool": "msprof",
            "kernel": name[:160],
            "duration": duration,
            "unit": "us",
            "pipe_ratios": ratios,
            "dominant_bottleneck": signals["primary_bottleneck"],
            "bottleneck_signals": signals,
            **({"block_dim": block_dim} if block_dim is not None else {}),
        }


def parse_ncu_csv(csv_text: str) -> Iterator[dict[str, Any]]:
    """Parse NVIDIA Nsight Compute (ncu --csv) output into normalized profiler activity records."""
    header: list[str] = []
    units: dict[str, str] = {}
    for cells in csv.reader(io.StringIO(csv_text)):
        if "Kernel Name" in cells and NCU_METRICS[0] in cells:
            header = cells
            units = {}
            continue
        if not header or len(header) != len(cells):
            continue
        row = dict(zip(header, cells))
        if not row["Kernel Name"]:
            units = row
            continue
        duration = _parse_csv_number(row[NCU_METRICS[0]])
        if duration is None:
            continue
        metrics_pct: dict[str, float] = {}
        for key in NCU_METRICS[1:]:
            val = _parse_csv_number(row.get(key, ""))
            if val is not None:
                metrics_pct[key] = val
        yield {
            "platform": "cuda",
            "tool": "ncu",
            "kernel": row["Kernel Name"][:160],
            "duration": duration,
            "unit": units.get(NCU_METRICS[0]) or "unknown",
            "metrics_pct": metrics_pct,
        }


def _extract_profile_ratios(report: Mapping[str, Any]) -> tuple[dict[str, float], str | None, float | None]:
    if not isinstance(report, Mapping):
        return {}, None, None
    if report.get("available") is False or report.get("ai_core_none_detected") is True:
        return {}, None, None
    ratios: dict[str, float] = {}
    raw_ratios = report.get("pipe_ratios")
    if isinstance(raw_ratios, Mapping):
        for k, v in raw_ratios.items():
            val = _norm_ratio(v)
            if val is not None:
                ratios[str(k)] = round(val, 6)
    raw_pct = report.get("metrics_pct")
    if isinstance(raw_pct, Mapping):
        for k, v in raw_pct.items():
            pct = _finite_nonneg(v)
            if pct is not None and pct <= 100.0:
                ratios[str(k)] = round(pct / 100.0, 6)
    if not ratios:
        summary = report.get("summary")
        if isinstance(summary, Mapping):
            activities = summary.get("longest_activities")
            if isinstance(activities, list) and activities and isinstance(activities[0], Mapping):
                first = activities[0]
                for box_key in ("pipe_ratios", "metrics_pct"):
                    box = first.get(box_key)
                    if isinstance(box, Mapping):
                        for k, v in box.items():
                            if box_key == "metrics_pct":
                                pct = _finite_nonneg(v)
                                val = pct / 100.0 if pct is not None and pct <= 100.0 else None
                            else:
                                val = _norm_ratio(v)
                            if val is not None:
                                ratios[str(k)] = round(val, 6)
    dom_raw = report.get("dominant_bottleneck")
    dom = str(dom_raw) if isinstance(dom_raw, str) and dom_raw and dom_raw != "empty_or_aicorenone" else None
    stall: float | None = None
    for k, v in ratios.items():
        if "stall" in k.lower() or "conflict" in k.lower():
            stall = max(stall or 0.0, v)
    if dom is None and ratios:
        canon = {canonical_pipe_key(k): v for k, v in ratios.items()}
        mte2 = canon.get("pipe_mte2", canon.get("pipe_dram", 0.0))
        mte3 = canon.get("pipe_mte3", 0.0)
        mte1 = canon.get("pipe_mte1", 0.0)
        fixpipe = canon.get("pipe_fixpipe", 0.0)
        comp = max(canon.get("pipe_mac", 0.0), canon.get("pipe_vec", 0.0), canon.get("pipe_sm", 0.0))
        scalar = canon.get("pipe_scalar", 0.0)
        if mte2 >= 0.70 and comp >= 0.70:
            dom = "dual_saturated"
        elif fixpipe >= 0.65 and fixpipe >= max(mte2, comp, mte3):
            dom = "fixpipe_writeback"
        elif mte1 >= 0.65 and mte1 >= max(mte2, comp, mte3):
            dom = "mte1_l1_to_l0"
        elif mte2 >= 0.55 and mte2 >= max(comp, mte3):
            dom = "cuda_dram_bandwidth" if "pipe_dram" in canon and "pipe_mte2" not in canon else "gm_read_mte2"
        elif mte3 >= 0.50 and mte3 >= max(comp, mte2):
            dom = "gm_write_mte3"
        elif comp >= 0.55:
            if "pipe_sm" in canon and "pipe_mac" not in canon and "pipe_vec" not in canon:
                dom = "cuda_tensor_compute"
            else:
                dom = "cube_compute" if canon.get("pipe_mac", 0.0) >= canon.get("pipe_vec", 0.0) else "vector_compute"
        elif scalar >= 0.40:
            dom = "scalar_overhead"
        elif max((mte2, mte3, mte1, fixpipe, comp, scalar), default=0.0) < 0.25:
            dom = "ub_or_launch_stall"
        else:
            dom = "balanced_or_mixed"
    return ratios, dom, stall


def update_fingerprint_profile(
    fp: PerformanceFingerprint,
    profile_report: Mapping[str, Any] | None,
    *,
    candidate_sha256: str | None = None,
) -> PerformanceFingerprint:
    """Attach PMU pipeline ratios without altering cold-state latency measurements."""
    if not profile_report:
        return PerformanceFingerprint.from_dict(fp.to_dict())
    declared = profile_report.get("candidate_sha256")
    if declared and candidate_sha256 and declared != candidate_sha256:
        return PerformanceFingerprint.from_dict(fp.to_dict())
    source = candidate_sha256 or declared
    if source and fp.runtime.candidate_sha256 and source != fp.runtime.candidate_sha256:
        return PerformanceFingerprint.from_dict(fp.to_dict())
    ratios, dom, stall = _extract_profile_ratios(profile_report)
    if not ratios and dom is None:
        return PerformanceFingerprint.from_dict(fp.to_dict())
    rt = RuntimeFeedback.from_dict(fp.runtime.to_dict())
    if source and not rt.has_eval():
        rt.candidate_sha256 = str(source)
    if ratios:
        rt.pipe_ratios = dict(ratios)
    if dom is not None:
        rt.dominant_bottleneck = dom
    if stall is not None:
        rt.stall_ratio = round(stall, 6)
    return PerformanceFingerprint(
        workload_id=fp.workload_id,
        bounds=PerformanceBounds.from_dict(fp.bounds.to_dict()),
        constraints=WorkloadConstraints.from_dict(fp.constraints.to_dict()),
        runtime=rt,
    )


def _bounded_feature(key: str, value: float) -> float:
    if key == "log_speedup":
        return (1.0 + math.tanh(value * 0.5)) * 0.5
    return max(0.0, min(1.0, value))


def fingerprint_distance(
    a: Mapping[str, float],
    b: Mapping[str, float],
    *,
    vector_mode: str = "full",
) -> float:
    finite_a = filter_fingerprint_vector(a, vector_mode)
    finite_b = filter_fingerprint_vector(b, vector_mode)
    shared = sorted(set(finite_a) & set(finite_b))
    if not shared:
        return 0.0
    mse = sum((finite_a[k] - finite_b[k]) ** 2 for k in shared) / float(len(shared))
    return round(math.sqrt(mse), 6)


def fingerprint_similarity(
    a: Mapping[str, float],
    b: Mapping[str, float],
    *,
    vector_mode: str = "full",
    query_coverage: Mapping[str, int] | None = None,
    workload_count: int | None = None,
) -> float:
    """Coverage-weighted continuous similarity (Eq. 11) respecting masked unobserved axes."""
    finite_a = filter_fingerprint_vector(a, vector_mode)
    finite_b = filter_fingerprint_vector(b, vector_mode)
    shared = sorted(set(finite_a) & set(finite_b))
    if not shared:
        return 0.0
    if str(vector_mode).strip().lower() == "coverage_weighted":
        weights = {k: 1.0 for k in shared}
        if query_coverage is not None:
            if type(workload_count) is not int or workload_count <= 0:
                return 0.0
            for k in shared:
                count = query_coverage.get(k, 0)
                weights[k] = count / workload_count if type(count) is int and 0 <= count <= workload_count else 0.0
        support = math.fsum(weights.values())
        if support <= 0.0:
            return 0.0
        mse = math.fsum(
            weights[k] * (_bounded_feature(k, finite_a[k]) - _bounded_feature(k, finite_b[k])) ** 2
            for k in shared
        ) / support
        coverage = support / math.sqrt(len(finite_a) * len(finite_b))
        return round(math.exp(-2.0 * math.sqrt(mse)) * coverage, 6)
    mse = sum((finite_a[k] - finite_b[k]) ** 2 for k in shared) / float(len(shared))
    rms = math.sqrt(mse)
    coverage = float(len(shared)) / float(min(len(finite_a), len(finite_b)))
    return round(math.exp(-2.0 * rms) * coverage, 6)


def dominant_pressure(vector: Mapping[str, float]) -> str:
    observed = filter_fingerprint_vector(vector, "coverage_weighted")
    return max((k for k in PRESSURE_AXES if observed.get(k, 0.0) > 0.0), key=lambda k: observed[k], default="")


def bottleneck_shift_bonus(
    query: Mapping[str, float],
    before: Mapping[str, float],
    after: Mapping[str, float],
) -> float:
    """Credit relative relief on the query's dominant pressure axis."""
    axis = dominant_pressure(query)
    if not axis:
        return 0.0
    start = filter_fingerprint_vector(before, "coverage_weighted").get(axis)
    end = filter_fingerprint_vector(after, "coverage_weighted").get(axis)
    if start is None or end is None or start <= 0.0 or end >= start:
        return 0.0
    return round(0.25 * min(1.0, (start - end) / start), 6)


def average_fingerprint_vectors(vectors: Sequence[Mapping[str, float]]) -> dict[str, float]:
    buckets: dict[str, list[float]] = {}
    for vec in vectors:
        for k, v in vec.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                buckets.setdefault(k, []).append(float(v))
    return {k: round(sum(vals) / float(len(vals)), 6) for k, vals in sorted(buckets.items()) if vals}


def aggregate_bucket_fingerprint(
    fingerprints: Mapping[str, PerformanceFingerprint],
    workload_ids: Sequence[str],
    *,
    include_runtime: bool = True,
) -> dict[str, Any]:
    """Aggregate per-workload fingerprints across a bucket into phi_bar_p(W_m)."""
    wids = [w for w in workload_ids if w in fingerprints]
    vectors = [fingerprints[w].to_vector(include_runtime=include_runtime) for w in wids]
    mean_vec = average_fingerprint_vectors(vectors)
    axis_coverage: dict[str, int] = {}
    for vec in vectors:
        for k in vec:
            axis_coverage[k] = axis_coverage.get(k, 0) + 1

    pmu_bns = [
        fingerprints[w].runtime.dominant_bottleneck
        for w in wids
        if fingerprints[w].runtime.dominant_bottleneck not in (None, "", "empty_or_aicorenone")
    ]
    static_bns = [
        fingerprints[w].bounds.theoretical_bottleneck
        for w in wids
        if fingerprints[w].bounds.theoretical_bottleneck not in (None, "", "unknown")
    ]
    if pmu_bns:
        counts: dict[str, int] = {}
        for bn in pmu_bns:
            counts[str(bn)] = counts.get(str(bn), 0) + 1
        dominant = sorted(counts, key=lambda k: (-counts[k], k))[0]
        source = "pmu"
    elif static_bns:
        unique_static = sorted(set(static_bns))
        dominant = unique_static[0] if len(unique_static) == 1 else "mixed"
        source = "roofline"
    else:
        dominant = "unknown"
        source = "none"

    measured = [w for w in wids if fingerprints[w].runtime.has_eval()]
    profiled = [w for w in wids if fingerprints[w].runtime.has_profile()]
    speedup_map = {
        w: float(fingerprints[w].runtime.speedup)
        for w in measured
        if fingerprints[w].runtime.speedup is not None and fingerprints[w].runtime.speedup > 0.0
    }
    summary: dict[str, Any] = {
        "workload_ids": wids,
        "workload_count": len(wids),
        "measured_count": len(measured),
        "profiled_count": len(profiled),
        "dominant_bottleneck": dominant,
        "bottleneck_group": BOTTLENECK_GROUPS.get(dominant, "unknown"),
        "bottleneck_source": source,
        "vector": mean_vec,
        "axis_coverage": dict(sorted(axis_coverage.items())),
    }
    if speedup_map:
        ordered = sorted(speedup_map.items(), key=lambda kv: kv[1])
        k_tail = max(1, int(math.ceil(0.20 * len(ordered))))
        tail_vals = [v for _, v in ordered[:k_tail]]
        summary["tail20_speedup"] = round(math.exp(sum(math.log(v) for v in tail_vals) / float(len(tail_vals))), 6)
        summary["regime_skew"] = round(ordered[-1][1] / ordered[0][1], 6) if ordered[0][1] > 0.0 else None
        summary["worst_workload_id"] = ordered[0][0]
    return summary
