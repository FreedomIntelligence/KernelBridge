"""Accelerator specifications and three-bound Roofline performance modeling."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class HardwareSpec:
    """Physical accelerator parameters for Roofline bounds and static constraints."""

    name: str
    platform: str
    peak_tflops: float
    hbm_bw_gbps: float
    launch_overhead_us: float
    onchip_capacity_bytes: float
    num_cores: int
    alignment_elems: int = 16

    def __post_init__(self) -> None:
        if self.peak_tflops <= 0.0 or not math.isfinite(self.peak_tflops):
            raise ValueError("peak_tflops must be positive and finite")
        if self.hbm_bw_gbps <= 0.0 or not math.isfinite(self.hbm_bw_gbps):
            raise ValueError("hbm_bw_gbps must be positive and finite")
        if self.launch_overhead_us < 0.0 or not math.isfinite(self.launch_overhead_us):
            raise ValueError("launch_overhead_us must be non-negative and finite")
        if self.onchip_capacity_bytes <= 0.0 or not math.isfinite(self.onchip_capacity_bytes):
            raise ValueError("onchip_capacity_bytes must be positive and finite")
        if self.num_cores < 1:
            raise ValueError("num_cores must be >= 1")
        if self.alignment_elems < 1:
            raise ValueError("alignment_elems must be >= 1")

    @property
    def peak_flops_per_sec(self) -> float:
        return self.peak_tflops * 1e12

    @property
    def hbm_bw_bytes_per_sec(self) -> float:
        return self.hbm_bw_gbps * 1e9

    @property
    def ridge_point(self) -> float:
        """Hardware Roofline ridge point I* = Pi / beta (FLOPs / byte)."""
        return self.peak_flops_per_sec / self.hbm_bw_bytes_per_sec

    @property
    def launch_overhead_ms(self) -> float:
        return self.launch_overhead_us * 1e-3

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "ridge_point": round(self.ridge_point, 4),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HardwareSpec:
        return cls(
            name=str(data.get("name") or "custom"),
            platform=str(data.get("platform") or "generic").strip().lower(),
            peak_tflops=float(data["peak_tflops"]),
            hbm_bw_gbps=float(data["hbm_bw_gbps"]),
            launch_overhead_us=float(data.get("launch_overhead_us", 10.0)),
            onchip_capacity_bytes=float(data["onchip_capacity_bytes"]),
            num_cores=int(data["num_cores"]),
            alignment_elems=int(data.get("alignment_elems", 16)),
        )


ASCEND_910C = HardwareSpec(
    name="ascend_910c",
    platform="ascend",
    peak_tflops=280.0,
    hbm_bw_gbps=1600.0,
    launch_overhead_us=12.0,
    onchip_capacity_bytes=192.0 * 1024.0,
    num_cores=48,
    alignment_elems=16,
)

NVIDIA_H100 = HardwareSpec(
    name="nvidia_h100",
    platform="cuda",
    peak_tflops=989.0,
    hbm_bw_gbps=3350.0,
    launch_overhead_us=5.0,
    onchip_capacity_bytes=228.0 * 1024.0,
    num_cores=132,
    alignment_elems=16,
)

HARDWARE_PRESETS: dict[str, HardwareSpec] = {
    "ascend_910c": ASCEND_910C,
    "ascend910c": ASCEND_910C,
    "910c": ASCEND_910C,
    "nvidia_h100": NVIDIA_H100,
    "h100": NVIDIA_H100,
}


def resolve_hardware(spec: str | HardwareSpec | Mapping[str, Any]) -> HardwareSpec:
    """Resolve a hardware preset name, HardwareSpec instance, or dictionary."""
    if isinstance(spec, HardwareSpec):
        return spec
    if isinstance(spec, str):
        key = spec.strip().lower().replace("-", "_")
        if key in HARDWARE_PRESETS:
            return HARDWARE_PRESETS[key]
        raise ValueError(f"Unknown hardware preset: {spec!r}. Available: {sorted(HARDWARE_PRESETS)}")
    if isinstance(spec, Mapping):
        if "preset" in spec and len(spec) == 1:
            return resolve_hardware(str(spec["preset"]))
        if "preset" in spec:
            base = resolve_hardware(str(spec["preset"]))
            merged = {**asdict(base), **{k: v for k, v in spec.items() if k != "preset"}}
            return HardwareSpec.from_dict(merged)
        return HardwareSpec.from_dict(spec)
    raise TypeError(f"Unsupported hardware specification: {type(spec).__name__}")


@dataclass(frozen=True)
class RooflineEstimate:
    """Three-bound Roofline latency lower bound L(w) and predicted regime."""

    launch_ms: float
    memory_ms: float | None
    compute_ms: float | None
    lower_bound_ms: float | None
    arithmetic_intensity: float | None
    ridge_point: float
    regime: str  # "launch" | "memory" | "compute" | "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) and fval > 0.0 else None


def roofline_lower_bound(
    hardware: HardwareSpec,
    *,
    flops: float | None,
    bytes_moved: float | None,
    sol_override_ms: float | None = None,
) -> RooflineEstimate:
    """Evaluate Eq. (2): L(w) = max(T_launch, Bytes(w)/beta, FLOPs(w)/Pi)."""
    launch_ms = hardware.launch_overhead_ms
    ridge = hardware.ridge_point
    fl = _positive(flops)
    bm = _positive(bytes_moved)
    override = _positive(sol_override_ms)

    mem_ms = (bm / hardware.hbm_bw_bytes_per_sec) * 1e3 if bm is not None else None
    comp_ms = (fl / hardware.peak_flops_per_sec) * 1e3 if fl is not None else None
    intensity = (fl / bm) if (fl is not None and bm is not None) else None

    if mem_ms is not None and comp_ms is not None:
        raw_lb = max(launch_ms, mem_ms, comp_ms)
        if launch_ms >= mem_ms and launch_ms >= comp_ms and launch_ms > 0.0:
            regime = "launch"
        elif intensity is not None and intensity > ridge:
            regime = "compute"
        else:
            regime = "memory"
    elif mem_ms is not None:
        raw_lb = max(launch_ms, mem_ms)
        regime = "launch" if launch_ms >= mem_ms and launch_ms > 0.0 else "memory"
    elif comp_ms is not None:
        raw_lb = max(launch_ms, comp_ms)
        regime = "launch" if launch_ms >= comp_ms and launch_ms > 0.0 else "compute"
    else:
        raw_lb = override
        regime = "unknown"

    lb = override if override is not None else raw_lb
    return RooflineEstimate(
        launch_ms=round(launch_ms, 6),
        memory_ms=round(mem_ms, 6) if mem_ms is not None else None,
        compute_ms=round(comp_ms, 6) if comp_ms is not None else None,
        lower_bound_ms=round(lb, 6) if lb is not None else None,
        arithmetic_intensity=round(intensity, 4) if intensity is not None else None,
        ridge_point=round(ridge, 4),
        regime=regime,
    )


def estimate_gqa_work(shape: Mapping[str, Any]) -> tuple[float, float]:
    """Analytically estimate (FLOPs, Bytes) for a Grouped-Query Attention shape."""
    b = float(shape.get("B", shape.get("batch_size", 1)))
    sq = float(shape.get("Sq", shape.get("query_len", shape.get("seq_len", 1))))
    sk = float(shape.get("Sk", shape.get("Skv", shape.get("kv_len", sq))))
    nq = float(shape.get("Nq", shape.get("num_heads", shape.get("num_qo_heads", 1))))
    nkv = float(shape.get("Nkv", shape.get("num_kv_heads", nq)))
    d = float(shape.get("D", shape.get("head_dim", 128)))
    causal = bool(shape.get("causal", shape.get("is_causal", False)))
    dtype = str(shape.get("dtype", "fp16")).strip().lower()
    elem_bytes = 1.0 if dtype in {"fp8", "float8", "int8"} else (4.0 if dtype in {"fp32", "float32"} else 2.0)

    # QK^T + PV matrix multiplies: 4 * B * Nq * Sq * Sk * D (halved on causal prefill when Sq == Sk > 1)
    effective_pairs = (sq * sk * 0.5) if (causal and sq == sk and sq > 1.0) else (sq * sk)
    flops = 4.0 * b * nq * effective_pairs * d
    # Off-chip memory traffic: read Q, K, V and write O
    bytes_moved = elem_bytes * b * (2.0 * nq * sq * d + 2.0 * nkv * sk * d)
    return flops, bytes_moved
