# KernelBridge Core

Zero-dependency Python 3.11+ implementation of the core KernelBridge mechanisms:

1. **Unified Performance Fingerprinting (`hardware.py`, `fingerprint.py`)**:
   - Three-bound Roofline latency model (`L(w) = max(T_launch, Bytes/beta, FLOPs/Pi)`) with hardware presets for Ascend 910C, NVIDIA H100, and custom accelerators.
   - 6D static workload fingerprint (`bound_compute`, `bound_memory`, `onchip_pressure`, `alignment_pressure`, `control_pressure`, `precision_pressure`).
   - Cross-platform runtime & PMU mapper (`msprof` on Ascend, `ncu` on NVIDIA) into unified 5-group utilization + `log_speedup` + Roofline `sol_gap` with unobserved axes masked (never zero-filled).
   - Coverage-weighted continuous similarity (Eq. 11) and ablation projection views.
2. **Roofline-Guided Parallel Divide-and-Conquer Search & Shape Router (`search.py`, `router.py`)**:
   - Static Roofline + fingerprint bucketing (*Divide*).
   - Adaptive latency-gap budget scheduling (`G_m`), conflict-driven recursive bucket splitting, single-workload-guarded merging, and search-space evolution (*Conquer*).
   - Lightweight shape-aware runtime decision tree `R(w)` with verified-domain fallback guard `p_fb` (*Combine*).
3. **Closed-Loop Fingerprint-Guided Context Evolution (`context.py`, `curation.py`)**:
   - External rule store `K_v` with quadruples `e = (phi_e, c_e, X_e, sigma_e)` and exclusion-aware fingerprint retrieval `q(phi_bar_p, K_v)`.
   - Editable hardware constraints ledger `D_t` with automatic soft-constraint retraction, Milestone Replay rollback, and bounded priority-ordered working context reconstruction `C_t`.
   - Code-diff verified offline curation (`K_v -> K_{v+1}`) with four-way updates: Add, Strengthen, Narrow, and Retire.
4. **CLI & End-to-End Offline Demo (`cli.py`, `demo_gqa.py`)**:
   - Run `./kernelagent workflow demo` for a reproducible offline 20-workload GQA Divide -> Conquer -> Combine and context evolution walkthrough.
