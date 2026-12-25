<div align="center">

<h1>KernelBridge</h1>

<h3><em>The SOTA Solution in CANN-Bench: Roofline-Guided Parallel Kernel Search and Evolving Context</em></h3>

<p>
  <img src="https://img.shields.io/badge/Status-Released-2E7D32?style=for-the-badge" alt="Status: Released">
  <img src="https://img.shields.io/badge/CANN--Bench-SOTA-B8533E?style=for-the-badge" alt="CANN-Bench SOTA">
  <img src="https://img.shields.io/badge/Seeking-Ascend%20950DT%20%2F%20950PR-D97706?style=for-the-badge" alt="Seeking Ascend 950DT / 950PR">
  <img src="https://img.shields.io/badge/Technical%20Report-Coming%20Soon-1F3A5F?style=for-the-badge&logo=arxiv&logoColor=white" alt="Technical Report: Coming Soon">
  <img src="https://img.shields.io/badge/Project%20Page-Coming%20Soon-3F3F46?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Project Page: Coming Soon">
  <a href="https://github.com/FreedomIntelligence/KernelBridge"><img src="https://img.shields.io/badge/Code-GitHub-3F3F46?style=for-the-badge&logo=github&logoColor=white" alt="Code"></a>
  <a href="source/LICENSE"><img src="https://img.shields.io/badge/License-MIT-3F3F46?style=for-the-badge" alt="License"></a>
</p>

<p align="center" width="84%">
  <strong>Breaking the spatial and temporal ceilings of LLM kernel optimization.</strong><br>
  KernelBridge combines <em>Roofline-guided parallel divide-and-conquer search</em> with a <em>fingerprint-indexed evolving external context</em> — automatically specializing kernels across conflicting workload shapes and adapting across shifting hardware bottlenecks on Huawei Ascend NPUs and NVIDIA GPUs.
</p>

<br>

<img src="assets/fig_kernelbridge_workflow.png" alt="KernelBridge Overall Architecture" width="100%">
<p>
  <sub>
    <strong>KernelBridge Overall Architecture.</strong>
    <strong>Part I · Roofline-guided parallel search:</strong> partitions workloads by static fingerprint (<em>Divide</em>), optimizes per-bucket specialists in parallel with profiling feedback and dynamic Split/Merge (<em>Conquer</em>), and dispatches via a lightweight shape router with safe fallback (<em>Combine</em>).
    <strong>Part II · Fingerprint-guided context evolution:</strong> queries an external rule store by live profiling fingerprint, skips failing rules, verifies code diffs from execution records, and selectively adds, strengthens, narrows, or retires shared rules.
  </sub>
</p>

</div>

> [!IMPORTANT]
> **Seeking Ascend 950DT / 950PR Access:** We are actively seeking **Huawei Ascend 950DT / 950PR** NPU compute access and collaboration to extend KernelBridge's kernel optimization and CANN-Bench evaluation to next-generation Ascend hardware. If you can help or would like to collaborate, please open an issue or reach out via GitHub.

---

## 🏆 CANN-Bench Leaderboard & Results

<div align="center">
  <img src="assets/cannbench_leaderboard.png" alt="KernelBridge Rank #1 on CANN-Bench 2.1 (Ascend A3, 2026-12-22)" width="100%">
  <p>
    <sub>
      <strong>CANN-Bench 2.1 Leaderboard Snapshot (2026-12-22, Ascend A3, official tasks, default verified view).</strong>
      <strong>KernelBridge</strong> ranks <strong>#1</strong> with a total score of <strong>7744.14</strong>, average score <strong>66.76</strong>, <strong>0.970×</strong> speedup vs. the AI baseline, <strong>58/60</strong> submitted operators, and <strong>99.3%</strong> test-case pass rate.
    </sub>
  </p>
</div>

> [!TIP]
> **Released & SOTA on CANN-Bench:** KernelBridge ranks **#1** on CANN-Bench 2.1 (Ascend A3, `7744.14`), achieves a **1.54×** geometric-mean speedup over the vendor `CANN-Ops` baseline across all 20 Ascend 910C Grouped-Query Attention (GQA) workloads (winning **20/20** shapes), raises CANN-Bench v1.1 pass rate to **76.1%**, cuts CUDA first-hit compilation cost by **32.2%** on Kimi K3 KernelBench (`14.9 → 10.1` vs. K-Search; up to **33.8%** on DeepSeek V4.1 Flash, `14.8 → 9.8`), and improves held-out cross-operator success by **+21.5 pp** on Ascend and **+13.2 pp** on CUDA.

---

## ✨ Why KernelBridge?

Production neural-network operators such as **MLA Prefill**, **MLA Decode**, **Grouped-Query Attention (GQA)**, and **FP8 MoE** must serve inputs spanning radically different hardware regimes — from launch-bound short decoding to compute-bound long prefill. Existing LLM kernel agents hit two fundamental walls:

- **Spatial conflict across workloads:** A single rewrite that accelerates one shape can severely regress another. Even at the *exact same arithmetic intensity* (`32 FLOPs/byte`) on Ascend 910C, a short-decode GQA specialist hits **3.19×** on 4-token decoding while a long-prefill kernel drops to **0.39×** — and on 128-token prefill, the preference completely reverses (**0.11×** vs. **1.68×**).
- **Temporal drift across iterations:** Relieving one bottleneck (e.g., Softmax vector stalls) exposes the next (e.g., Cube compute or HBM tiling). Appending raw logs triggers context compaction collapse (**94.54%** wasted overhead and **0.12%** kernel edits at compaction offset `+1`), while static tip libraries inject stage-mismatched advice that causes resource overflows and numerical failures.

<div align="center">
  <img src="assets/fig_gqa_conflict.png" alt="Per-Workload Speedup Reversal and Regime Geometric Mean Across 20 Ascend 910C GQA Workloads" width="100%">
  <p>
    <sub>
      <strong>Cross-workload speedup conflict on 20 Ascend 910C GQA workloads.</strong>
      (a) Per-workload speedup reversal across Short (<code>#1–7</code>), BW (<code>#8–12</code>), and Long (<code>#13–20</code>) regimes — even at identical arithmetic intensity (<code>I = 32</code>), <code>#7</code> 4-token decode flips from <strong>3.19× vs. 0.39×</strong> to <strong>0.11× vs. 1.68×</strong> on <code>#8</code> 128-token prefill;
      (b) Regime &amp; full-suite geometric mean showing routed specialists reach <strong>1.54×</strong> (<strong>+41.5%</strong> vs. <code>p_long</code>).
    </sub>
  </p>
</div>

<br>

<table>
  <tr>
    <td width="33.3%" valign="top">
      <h4>🎯 Workload-Specific Specialization</h4>
      Partitions heterogeneous shapes via 6D static fingerprints, optimizes per-bucket specialists in parallel with adaptive Roofline budgeting, and dispatches inputs through a lightweight shape router with a verified fallback (end-to-end timings include dispatch overhead).
    </td>
    <td width="33.3%" valign="top">
      <h4>🧠 Fingerprint-Indexed Context</h4>
      Keeps raw execution traces outside the prompt and rebuilds a clean, bounded context each turn — indexing cross-operator rules by live profiling fingerprints to reach <code>1.0×</code> <strong>2× faster</strong> in post-fork turns on Ascend 910C GQA (Turn 12 vs. Turn 24) with <strong>zero failures</strong>.
    </td>
    <td width="33.3%" valign="top">
      <h4>⚡ Cross-Platform &amp; Model-Agnostic</h4>
      Projects platform-specific counters (<code>msprof</code> 7-pipe on Ascend 910C, <code>ncu</code> on NVIDIA H100) into one unified representation, generalizing across five frontier LLM backbones.
    </td>
  </tr>
</table>

---

## 🧩 Core Design Principles

<table>
  <tr>
    <td width="50%" valign="top">
      <h4>🔀 Roofline-Guided Parallel Divide-and-Conquer</h4>
      Rather than forcing conflicting shapes into one compromised kernel, KernelBridge decomposes the suite via a 6D static workload fingerprint <code>φ_w(w)</code> (2 Roofline bounds + 4 hardware constraints: capacity, alignment, parallelism, precision). Parallel agents optimize each bucket under adaptive latency-gap budgeting <code>G_m</code>, dynamically <strong>splitting</strong> clashing workloads and <strong>merging</strong> compatible ones before assembling a compact shape router <code>R(w)</code> guarded by a verified fallback <code>p_fb</code>.
    </td>
    <td width="50%" valign="top">
      <h4>🔄 Closed-Loop Context Evolution</h4>
      Optimization rules live outside the prompt as structured quadruples <code>e = (φ_e, c_e, X_e, σ_e)</code> capturing bottleneck fingerprint, concise guidance, exclusion boundaries, and verified speedup history. At every step, KernelBridge skips excluded/regressive rules and injects only top-<em>k</em> fingerprint-matched hints. Offline curation checks actual <strong>code diffs</strong> before crediting wins — selectively <strong>adding</strong>, <strong>strengthening</strong>, <strong>narrowing</strong>, or <strong>retiring</strong> rules from <code>K_v → K_{v+1}</code>.
    </td>
  </tr>
</table>

---

## 🔬 Framework Walkthrough & Key Findings

### 01 · Roofline-Guided Parallel Search (`Divide → Conquer → Combine`)

Starting from a pre-verified general fallback kernel `p_fb`, KernelBridge partitions workloads by static Roofline bounds and hardware constraints, runs parallel profile-guided searches coordinated by remaining latency gap `G_m`, refines buckets via conflict-driven splits and guarded merges, and compiles a lightweight shape router `R(w)` (whose dispatch overhead is included in end-to-end timings). On 20 Ascend 910C GQA workloads, routing `p_short` (7 decode shapes) and `p_long` (13 bandwidth/long shapes) lifts full-suite speedup to **1.54×** — outperforming the long-only specialist (`1.09×`) by **+41.5%** and a single jointly tuned kernel (`0.85×`) by **+80.8%**.

<div align="center">
  <img src="assets/fig_section3_search.png" alt="Roofline-Guided Parallel Divide-and-Conquer Kernel Search on GQA" width="100%">
  <p>
    <sub>
      <strong>Roofline-guided parallel divide-and-conquer search.</strong>
      (a) Divide via 6D static workload fingerprint <code>φ_w(w)</code>; (b) Conquer via parallel bucket loops with live profiling diagnosis <code>φ_p</code> and dynamic Split/Merge; (c) Combine via lightweight shape router <code>R(w)</code> and safe fallback <code>p_fb</code> (<code>1.57×</code> across the 13 BW+Long workloads, broken down into <code>1.59×</code> BW and <code>1.56×</code> Long below).
    </sub>
  </p>
</div>

<br>

### 02 · Closed-Loop External Context Evolution

In a controlled 30-turn post-fork study on 20 Ascend 910C GQA workloads (starting from the same Turn-10 `0.48×` checkpoint with an identical 40-rule cross-operator pool), **KernelBridge** matches the active Softmax vector bottleneck on Turn 11 (`+72.0%` jump to `0.82×`), crosses the `1.0×` vendor baseline at **Turn 12** (`1.09×`, reaching `1.20×` by Turn 17) — **2× faster** in post-fork turns to `1.0×` than Static Flat-KB — sustains a **76.7%** valid pass rate, and incurs **0 failures**. By contrast, Static Flat-KB stalls until **Turn 24** (`-12 turns` slower) with **13 failures** (7 resource + 6 numerical failures, `36.7%` pass rate); by Turn 40, both single-kernel arms converge to comparable paired cold-L2 speedups (`1.04×` vs. `1.03×`). Across operators, offline evolution (`K_v → K_{v+1}`) raises held-out success by **+21.5 pp** on Ascend (`43.75% → 65.28%`) and **+13.2 pp** on CUDA (`47.22% → 60.42%`).

<div align="center">
  <img src="assets/fig_section4_context.png" alt="Pilot Study and Closed-Loop External Context Evolution" width="100%">
  <p>
    <sub>
      <strong>Pilot study and closed-loop external context evolution.</strong>
      (a) Real-data 30-turn post-fork study on 910C GQA: Evolving Context crosses <code>1.0×</code> <strong>12 turns faster</strong> than Static Flat-KB (<code>1.09×</code> at Turn 12 vs. Turn 24, i.e., 2× faster in post-fork turns to <code>1.0×</code>), with <strong>76.7%</strong> valid pass / <strong>0 fails</strong> vs. <strong>36.7%</strong> / <strong>13 fails</strong> (7 resource + 6 numerical; Turn-40 paired cold-L2 speedups reach <code>1.04×</code> vs. <code>1.03×</code> on single-kernel arms);
      (b) External store <code>K_v</code> → Fingerprint filter skipping exclusions <code>X_e</code> and ranking by <code>σ_e</code> → Bounded prompt (<code>Code p_t + State φ̄_p + Rules C_t</code>) with agent rewrite → Code-diff verified update <code>K_v → K_{v+1}</code> via <em>Strengthen</em>, <em>Narrow</em>, <em>Retire</em>, <em>Unchanged</em>, and <em>Add</em>.
    </sub>
  </p>
</div>

<br>

### 03 · Multi-Layer Performance Fingerprint & Cross-Operator Transfer

Because optimization rules are indexed by physical hardware bottlenecks rather than operator names, lessons transfer across distinct operators that share the same execution regime. As a kernel resolves one bottleneck (e.g., Stage 1 Softmax reduction stall → Stage 2 Cube reuse bottleneck), its profiling fingerprint shifts in the unified multi-layer space and automatically retrieves matching cross-operator mechanisms (such as `GEMM` operand reuse rather than mismatched `FlashAttn` rules).

<div align="center">
  <img src="assets/fig_fingerprint_anatomy.png" alt="Multi-Layer Anatomy and Cross-Operator Transfer of Performance Fingerprint" width="100%">
  <p>
    <sub>
      <strong>Multi-layer anatomy and cross-operator transfer of <code>φ_t(w)</code>.</strong>
      (a) Stage shift from Softmax stall to Cube reuse across 2D Physical Bounds, 4D Hardware Constraints, and 6D Runtime &amp; PMU axes; (b) Cross-operator physical bottleneck space; (c) Similarity-based retrieval, adaptation under <code>D_t</code>, and diff-verified library update.
    </sub>
  </p>
</div>

---

## 📊 Experimental Highlights

### Ascend 910C · 20-Workload GQA Suite (`CANN-Bench v2.1`)

| Kernel Variant | Short Decode (7/20) | Bandwidth (5/20) | Long Prefill (8/20) | Full-Suite GeoMean (20/20) |
| :--- | :---: | :---: | :---: | :---: |
| `p_short` (Launch-oriented specialist) | **1.49×** | 0.31× | 0.46× | 0.63× |
| `p_joint` (Single jointly tuned kernel) | 1.02× | 0.96× | 0.68× | 0.85× |
| `p_long` (Memory/Compute specialist) | 0.55× | **1.59×** | **1.56×** | 1.09× |
| **KernelBridge (Routed Specialists)** | **1.49×** | **1.59×** | **1.56×** | **1.54×** (+41.5% vs. `p_long`) |

### Cross-Platform & Multi-Model Evaluation (Kimi K3, Budget = 40 Compilations)

| Method | CANN-Bench v1.1 (`R40` ↑) | CANN-Bench v1.1 (`S40` ↑) | CANN-Bench v1.1 (`C40` ↓) | KernelBench CUDA (`C40` ↓) | MultiKernelBench CUDA (`C40` ↓) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| K-Search | 69.2 ± 7.1% | 1.3 ± 0.1× | 18.8 ± 2.1 | 14.9 ± 0.9 | 13.3 ± 0.7 |
| KernelFoundry | 66.7 ± 7.6% | 1.3 ± 0.0× | 20.7 ± 2.7 | 15.1 ± 0.5 | 16.1 ± 0.7 |
| **KernelBridge (Ours)** | **76.1 ± 7.6%** | **1.4 ± 0.1×** | **18.1 ± 2.4** | **10.1 ± 0.7** | **10.1 ± 0.3** |

<sub><strong>Metric definitions:</strong> <code>R40</code> = percentage of tasks reaching <code>1.05×</code> speedup within 40 compilations; <code>S40</code> = mean best speedup across tasks (with <code>1×</code> fallback for non-improving/failing tasks); <code>C40</code> = capped first-hit compilation count to reach <code>1.05×</code>; <code>±</code> = sample standard deviation across 3 runs.</sub>

> Across all five evaluated LLM backbones (**Kimi K3**, **DeepSeek V4.1 Flash**, **GPT-5.6 Sol**, **Claude Opus 4.8**, **GLM-5.3**; 588 total tasks), KernelBridge achieves the highest `R40` pass rate across all five backbones and the lowest `C40` compilation cost on **4 of 5** backbones (with Claude Opus 4.8 slightly trailing K-Search at `14.6` vs. `14.5`). On CUDA KernelBench, it cuts first-hit compilation cost by **32.2%** on Kimi K3 (`14.9 → 10.1` vs. K-Search) and up to **33.8%** on DeepSeek V4.1 Flash (`14.8 → 9.8`).

---

## 🌐 KernelBridge Core Components

<table>
  <tr>
    <td width="33.3%" valign="top">
      <h4>📐 Performance Fingerprint</h4>
      <sub><code>Core · Ascend &amp; CUDA</code></sub><br><br>
      Unified 6D static workload vector <code>φ_w</code> paired with a cross-platform 5-group runtime PMU mapper (<code>msprof</code> / <code>ncu</code>) for bottleneck diagnosis and stage similarity matching.
    </td>
    <td width="33.3%" valign="top">
      <h4>🧭 Parallel Search &amp; Router</h4>
      <sub><code>Core · Spatial</code></sub><br><br>
      Roofline gap-guided bucket scheduler with conflict-driven recursive splitting, single-workload-guarded merging, and lightweight shape-aware dispatch with fallback protection.
    </td>
    <td width="33.3%" valign="top">
      <h4>📚 Evolving Context Engine</h4>
      <sub><code>Core · Temporal</code></sub><br><br>
      External prompt reconstruction with Milestone Replay, code-diff gated rule attribution, and selective four-way offline knowledge curation (<code>K_v → K_{v+1}</code>).
    </td>
  </tr>
</table>

---

## 🚀 Quick Start & Usage

> [!NOTE]
> **Repository Scope (Shipped CLI vs. Paper Modules):** This repository currently ships the `./kernelagent` interactive TUI, operator pipeline, and Ascend NPU evaluation/restore tooling. Full integration of the paper's Roofline parallel search, performance fingerprinting, and evolving external context engine into `./kernelagent` is actively being merged in an upcoming PR.

KernelBridge is a general-purpose coding and operator-development agent powered by a Pi interactive interface, with session management, tool execution, and recovery handled by KernelBridge. Goal mode, operator evaluation, and NPU tools are enabled on demand.

### Installation

Supports Linux and macOS. Requires **Python 3.11+**, **Node 22.19+** (with Zstd support; Node 22 LTS recommended), and **npm**. Run from a fresh checkout, replacing each executable placeholder with your host's actual absolute path:

```sh
python3 -I -B install.py --verify-only
python3 -I -B install.py \
  --python /absolute/path/to/python3 \
  --node /absolute/path/to/node \
  --npm /absolute/path/to/npm
runtime/venv/bin/python -I -B -m pip install --no-deps --require-hashes \
  -r source/apps/agent/loopx-requirements.txt
./kernelagent --help
```

The installer ([`install.py`](install.py)) verifies the source manifest (`PIN_MANIFEST.json`), installs locked dependencies, builds the Python runtime, and records the install location. First-time installation requires internet access; if an installation attempt fails, retry from a fresh checkout. You can also run `bash restore.sh --install-only` ([`restore.sh`](restore.sh)) to automatically select a compatible Node environment.

### Model Configuration & CLI Launch

Copy the [config template](examples/codegen/config.example.json) to `~/.kernelbridge/config.json` and fill in your API endpoint, model name, and API key environment variable name. For DeepSeek, use the [DeepSeek template](examples/codegen/deepseek.example.json). Store API keys in environment variables rather than inside the repository or profile JSON.

```sh
./kernelagent
./kernelagent -C /absolute/project --config /absolute/model-config.json
./kernelagent --continue
./kernelagent resume
```

Interactive TUI commands: `/help` (show commands), `/model` (switch model), `/resume` (resume session), `/fork` (branch session), `/compact` (compact context), `/agents` (inspect subagents), `/trace` (open execution trace). Press `Esc` to interrupt the current run, and `/quit` to exit.

Run `/goal <objective>` to enable continuous execution and `/goal pause|resume|clear` to manage the goal. Without an explicit budget there is no cap on total tokens, tool calls, or quota; use `--budget` or configure an explicit budget when limits are required.

### Operator Optimization & NPU Tasks

Runtime utilities are organized under `examples/`: `operator_pipeline/` provides task pinning, candidate freezing, evaluation, ABBA paired benchmarking, diagnostics, and promotion; `cann/tools/` provides IR and profiler helpers; `scatter/` provides CPU and NPU drivers. Task directories under `examples/cann/` include editable inputs and native source templates.

```sh
./kernelagent tui --task /absolute/copied-task/task.json \
  --profile /absolute/npu-profile.json --output /absolute/new-run \
  --goal-from-task
```

Key requirements enforced by `examples/cann/prepare.py`:
- **Keep pinned inputs clean:** Copy example task directories outside the repository checkout before editing so `PIN_MANIFEST.json` / `install.py --verify-only` stays valid.
- **Disjoint `--output` directory:** `--output` must point to a new, non-existing directory outside both the source checkout and the task input directory (and must not traverse symlinks).
- **Goal mode for optimization:** Launching a task does not implicitly start a Goal; optimization tasks (`mode: "optimize"`) require `--goal-from-task` (with `goal.enabled: true` in the profile).
- **NPU profile configuration:** Start from the [NPU profile template](examples/cann/profiles/npu.example.json), replacing `"node": "/absolute/node"` with your actual absolute Node executable path and configuring `npu_python` / `npu_environment` alongside device address, CANN, Torch/`torch_npu`, permissions, and `diagnostics: true` (supply credentials via `api_key_env`, never raw keys in the profile). When no performance baseline is supplied, KernelBridge first establishes a correctness-passing candidate and benchmarks against it.

### Session Restore

```sh
bash restore.sh --run /absolute/archive/run --output /absolute/new-restored-run
```

The restorer validates both archive and source identity. Add `--profile /absolute/npu-profile.json --continue --mode optimize` to resume an operator optimization session (device execution environment is still provided by the profile).

### License

KernelBridge core is licensed under the MIT License ([`source/LICENSE`](source/LICENSE)). Bundled third-party examples and vendor utilities under `examples/cann/` (such as `examples/cann/tools/vendor/pypto/LICENSE` and `examples/cann/sigmoid-optimization/suite/LICENSE`) retain their respective licenses.

---

## 📋 Release Checklist

- [x] **Core Framework** — Roofline-guided parallel divide-and-conquer search & 6D/PMU performance fingerprinting
- [x] **Evolving External Context** — Bounded prompt reconstruction, Milestone Replay & diff-verified offline curation (`K_v → K_{v+1}`)
- [x] **Ascend 910C & CANN-Bench SOTA** — Rank #1 on CANN-Bench 2.1 Ascend A3 (`7744.14`), 1.54× GQA geometric-mean speedup (20/20 wins), and 76.1% CANN-Bench v1.1 pass rate
- [x] **Cross-Platform CUDA & 5-Model Sweep** — Evaluated across 588 tasks and 5 frontier LLM backbones (`32.2%` lower CUDA `C40` on Kimi K3 KernelBench; up to `33.8%` on DeepSeek V4.1 Flash)
- [ ] **Unified L4–L5 & FlashInfer-Bench Full Tables** — Complete six-system cross-platform benchmarks & end-to-end operator trajectory walkthroughs
- [ ] **Full Optimization Sessions on Hugging Face** — Release complete benchmark-scoring optimization sessions, trajectories, and verified kernel artifacts to Hugging Face
- [ ] **Ascend 950DT / 950PR Support** — Extend optimization and CANN-Bench evaluation to next-generation Ascend 950DT / 950PR hardware (seeking compute access & collaboration)

---

## 📝 Citation

If you find KernelBridge useful for your research or systems work, please consider citing:

```bibtex
@misc{kernelbridge2026,
  title  = {The SOTA Solution in CannBench: KernelBridge using Roofline-Guided Parallel Kernel Search and Evolving Context},
  author = {KernelBridge Team},
  year   = {2026}
}
```

## 🙏 Acknowledgements

KernelBridge builds upon the open-source AI accelerator and kernel benchmarking ecosystems, including **CANN-Bench**, **FlashInfer-Bench**, **KernelBench**, **MultiKernelBench**, **Ascend C / CANN**, and **CUDA**.

---

## Supported by

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/FreedomIntelligence/KernelBridge/main/assets/readme-supporters-dark.png">
  <img src="https://raw.githubusercontent.com/FreedomIntelligence/KernelBridge/main/assets/readme-supporters-light.png" alt="Sun Yat-sen University, CUHK-Shenzhen, Shenzhen Loop Area Institute, China Merchants Lion Rock AI Lab, AutoKernel, Shenzhen Research Institute of Big Data and Huawei" width="100%">
</picture>

[Sun Yat-sen University](https://www.sysu.edu.cn/) · [The Chinese University of Hong Kong, Shenzhen](https://www.cuhk.edu.cn/en) · [Shenzhen Loop Area Institute](https://www.slai.edu.cn/en) · [China Merchants Lion Rock AI Lab](https://lionrocklab.com/) · [AutoKernel](https://autokernel.cn/) · [Shenzhen Research Institute of Big Data](https://www.sribd.cn/en) · [Huawei](https://www.huawei.com/en/)
