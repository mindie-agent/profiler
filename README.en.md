<p align="center">
  <img src="assets/brand/profiler-logo.png" alt="mindie-profiler logo" width="128" height="128">
</p>

<h1 align="center">MindIE Agent Profiler (<code>mindie-profiler</code>)</h1>

<p align="center">
  <strong>Give your AI coding agent an Ascend NPU performance microscope — analyze multi-GB <code>msprof</code> and <code>torch_npu.profiler</code> artifacts in place without blowing up your LLM context window, producing nanosecond interval accounting, Host-Device launch correlation, memory attribution, and cross-run A/B diffs in seconds</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Release-v0.5.18-blue" alt="Release v0.5.18">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Interface-CLI%20%7C%20Python%20API%20%7C%20C7%20JSON-00ADD8" alt="CLI | Python API | C7 JSON">
  <img src="https://img.shields.io/badge/Target-Ascend%20NPU%20(A2%20%2F%20A3%20%2F%20A5)-FF6B00" alt="Ascend NPU">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"></a>
</p>

<p align="center">
  <a href="./README.md">中文</a> · <strong>English</strong> · <a href="#why-profiler">Why profiler?</a> · <a href="#quick-start">Quick Start</a> · <a href="#core-capabilities--cli-reference">Capabilities & CLI</a> · <a href="#real-world-usage-examples">Examples</a> · <a href="#documentation">Documentation</a> · <a href="https://github.com/mindie-agent/mindie-agent">MindIE Agent Main Repo</a>
</p>

---

## Why `profiler`?

When tuning LLM inference (`vLLM-Ascend`, `MindIE` multi-node `DP × TP × EP`) or custom kernels on Ascend NPUs, letting a general-purpose AI coding agent (Claude Code, Codex, Kimi Code, Cursor) inspect raw profiling artifacts directly hits five costly failure modes:

1. **Multi-GB traces blow up context windows and memory**: A single rank's `trace_view.json` or `ascend_pytorch_profiler_*.db` routinely exceeds 1 GB. Copying it locally or calling `json.load()` triggers OOMs and timeouts.
2. **Fragmented SQLite schemas across CANN versions**: String dictionaries live in `STRING_IDS`, device compute in `TASK` and `COMPUTE_TASK_INFO`, HCCL collectives in `COMMUNICATION_OP`, and host call stacks in `PYTORCH_API`, `CANN_API`, and `CONNECTION_IDS` (with version-dependent column names like `blockDim` vs. `blockNum`). Ad-hoc SQL queries written on the fly frequently miss joins or misread string IDs.
3. **Multi-stream overlap makes naive sums exceed 100% of wall time**: With concurrent NPU streams and fused compute-communication kernels (`MoeDistributeDispatch` / `MoeDistributeCombine`), summing individual kernel durations (`activity_sum`) can exceed actual wall-clock span, while kernels clipped at window boundaries distort P50/P90 latency percentiles.
4. **Broken attribution under async launch and `ACLGraph` replay**: Device idle time (`device_uncovered_ms`) is often misdiagnosed as slow Python host dispatch when it is actually waiting on a multi-card collective or stream sync. Worse, `ACLGraph` replays reuse `taskId` and `globalTaskId`, breaking naive 1:1 joins against `TASK_PMU_INFO`.
5. **Shape-blind hotspot grouping and apples-to-oranges A/B comparisons**: Grouping solely by `kernel_name` merges Prefill and Decode shapes into meaningless averages, and comparing runs with mismatched workload signatures leads to false speedup claims.

`mindie-profiler` (`mindie_profiler`) turns Ascend performance analysis into a **in-place, read-only deterministic accounting CLI and Python library**:

- **In-place read-only analysis of all Ascend profiler artifacts**: `analyze`, `correlate`, and `sql` enforce triple read-only SQLite locks (`mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer) on `ascend_pytorch_profiler_*.db` (`output.db`) and read `step_trace_time.csv`, `kernel_details.csv`, `op_summary.csv`, `operator_memory.csv`, and `memory_record.csv` directly without uploading gigabytes of raw traces into the LLM context window; `inventory`, `kernels`, and `research camodel` stream `trace_view.json` read-only via `ijson` without writing any SQLite sidecar index (`analyze` never reads `trace_view.json` directly).
- **Nanosecond Interval Union Accounting**: Computes exact integer-nanosecond interval unions and differences to separate window span (`observed_event_span_ms`), true union device busy time (`device_busy_union_ms`), summed stream activity (`device_activity_sum_ms`), and uncovered gaps (`device_uncovered_ms`) — preventing multi-stream overlap from exceeding 100% of wall time and excluding boundary-clipped kernels (`clipped_event_count`) from single-call P50/P90/Max distributions.
- **Shape-Preserving Hotspots & Dominant Bottleneck Classification**: Aggregates hotspots by `(rank_id, semantic_block, kernel_name, input_shapes, input_dtypes, input_formats)` and classifies dominant bottlenecks into `compute_bound`, `memory_bound`, `communication_bound`, `host_launch_bound`, `stream_sync_bound`, and `idle_gap`.
- **Shared `mindie-sim` Structure Mapping & Automatic Forward Segmentation (`mindie-model-structure/1`)**: Consumes `mindie-sim`'s model graph and fused subgraph boundaries via `analyze --structure` to map measured device events onto model layers, structural blocks (Attention / MLA / GDN / KDA / MoE / mHC), and isomorphic operator cohorts (`cohorts`), while automatically segmenting Decode and Prefill forward passes (`auto_segment_decode_forwards`). See the [Structure Attribution & Validation Guide](examples/structure/README.md).

```mermaid
flowchart LR
    Artifacts["📂 Remote Ascend Profiling Artifacts<br/>(output.db / kernel_details.csv /<br/>operator_memory.csv / .safetensors)"]
    CLI["🔬 mindie-profiler<br/>(In-Place Read-Only CLI & Python API)"]
    Union["⏱️ Nanosecond Interval Union Engine<br/>(Multi-Stream Dedup / Host-Device Join /<br/>P0-P4 Memory / A-B Comparability)"]
    C7["📄 mindie-profile-summary/1<br/>(Compact C7 JSON / Bottlenecks / Diffs)"]
    Consumer["🤖 AI Coding Agent<br/>(Diagnosis / Explicit Attribution / Verification)"]

    Artifacts -->|"Triple read-only SQLite lock"| CLI
    CLI -->|"Explicit step / time window"| Union
    Union -->|"Structured JSON (a few KB)"| C7
    C7 -->|"Zero multi-GB trace transfer"| Consumer
```

---

## Quick Start

Copy and paste this prompt into Claude Code, Codex, Kimi Code, DeepSeek Harness (DSH), or Google Antigravity (AGY) so your AI Agent installs and verifies `mindie-profiler` automatically:

```text
Please install and configure https://github.com/mindie-agent/profiler for me
```

<details>
<summary>🤖 <b>Instructions for AI Agents (Auto-Install & Usage Protocol)</b></summary>

If you are an AI Agent receiving the prompt above, follow these steps to install and verify `mindie-profiler` on the local machine or target remote Ascend container:

1. **Check Prerequisites**: Confirm Python `>= 3.11` is available. `mindie-profiler` installs and runs standalone (depends only on lightweight streaming `ijson`, with **zero hard dependency on `mindie-sim`**; `mindie-sim` is an optional companion package when full simulation/structure export is desired); basic CLI commands never initialize model weights or an NPU device context.
2. **Install the CLI and Package**:
   - Install the standalone release wheel (recommended for production):
     ```bash
     uv pip install \
       https://github.com/mindie-agent/profiler/releases/download/v0.5.18/mindie_profiler-0.5.18-py3-none-any.whl
     ```
   - Or install the latest development version from `main`:
     ```bash
     uv tool install git+https://github.com/mindie-agent/profiler@main
     ```
3. **Verify the Installation**:
   ```bash
   mindie-profiler --version
   mindie-profiler inventory --help
   mindie-profiler analyze --help
   ```
4. **Operational Guidelines for Agents**:
   - **Never download multi-GB `.db` or `trace_view.json` files into the local context**. Always run `mindie-profiler inventory --root <path>` in place on the remote host/container first, then select explicit step or time windows for `mindie-profiler analyze` or `correlate`.
   - Inform the user that installation is complete and you are ready to analyze any Ascend profiler directory.

</details>

---

## Core Capabilities & CLI Reference

`mindie-profiler` (equivalent to `python3 -m mindie_profiler`) provides **11 core profiling, diagnostic, and hardware-calibration capabilities** covering the full lifecycle from bounded capture and artifact discovery to nanosecond accounting, Host-Device correlation, triple-locked SQL queries, memory attribution & zero-tensor-I/O weight inspection, pure-CPU `ACLGraph` rules, unified v3 operator ABI inspection & reproducer generation, A/B comparison, cluster fabric calibration, and standalone silicon benchmarking:

| Subcommand / Entrypoint | What It Does | Supported Artifact Inputs | Output Schema / Key Deliverables |
| --- | --- | --- | --- |
| **`inventory`**<br/>`mindie-profiler inventory` | **In-place artifact discovery**: Lists rank directories, DB/CSV/Trace candidates, SQLite tables, native step / MSTX windows, and capture span in seconds without hashing multi-GB files by default | Profiling root dir, rank dir, `.db`, `kernel_details.csv`, `trace_view.json` | Inventory JSON with `rank_count`, `ranks`, `candidates`, `step_windows`, and `limitations` |
| **`analyze`**<br/>`mindie-profiler analyze` | **Explicit-window nanosecond accounting & source-hash supply certification**: Under triple read-only SQLite locks, computes multi-stream union busy time, semantic blocks, execution engines, and variant hotspots over `--step-window`, `--window`, `--steps-file`, or `--full-range` (authoritative DB/CSV only; never reads `trace_view.json` directly), with source-hash C7 issue-law certification | `ascend_pytorch_profiler_*.db` (`output.db`), `step_trace_time.csv`, `kernel_details.csv`, `op_summary.csv`, same-capture `status.json` | `mindie-profile-summary/1` (C7 JSON with `step_accounting`, `hotspots`, bottleneck breakdown, and `mindie-profiler-measured-supply/1`) |
| **`correlate`**<br/>`mindie-profiler correlate` | **Host-Device async launch correlation**: Under triple read-only SQLite locks, joins `PYTORCH_API` / `MSTX_EVENTS` $\to$ `CANN_API` $\to$ `CONNECTION_IDS` $\to$ `TASK` / `COMPUTE_TASK_INFO`, flags ambiguous `ACLGraph` replay task IDs, and inspects device idle gaps | Profiling root or rank directory containing an Ascend SQLite `.db` | Correlation JSON with `host.matched_task_count`, `aclgraph.ambiguous_count`, and `device_gaps` |
| **`compare`**<br/>`mindie-profiler compare` | **Baseline vs. candidate A/B diff**: Compares two C7 summaries or raw roots with mandatory workload identity (`input_signature`) verification (exit `3` on incomparable inputs, exit `4` on regression gate failure) | Two C7 summary JSONs, or `--{baseline,candidate}-root` / `--{base,cand}-*` | Comparison receipt JSON (`comparable: true/false`, speedup ratios, and regression tables) |
| **`sql`**<br/>`mindie-profiler sql` | **Triple-locked read-only SQL queries**: Runs `SELECT` / `WITH` / `EXPLAIN` against `output.db` with `mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer, row cap (`--limit` / `--max-rows`, overflow errors instead of silent truncation), deadline (`--timeout-s`), and automatic `STRING_IDS` resolution | `ascend_pytorch_profiler_*.db` / `output.db` + SQL query string or file | `mindie-profiler-sql/1` JSON with `columns`, `rows`, `row_count`, and `elapsed_ms` |
| **`memory`**<br/>`mindie-profiler memory {attribute\|forensics\|compare\|weights}` | **P0–P4 HBM attribution, leak forensics, peak diffing & 8-byte `.safetensors` zero-tensor-I/O inspection**: `attribute` reconciles P0–P4 HBM sources with explicit residuals; `forensics` detects step-monotonic leaks & fragmentation; `compare` diffs memory peaks; `weights` parses only the 8-byte header length + JSON metadata (zero tensor payload I/O) | Memory manifests, startup logs, `operator_memory.csv`, `memory_record.csv`, `.safetensors` weight dirs | `mindie-memory-attribution/1`, `mindie-memory-forensics/1`, peak comparison JSON, and header-only weight summary |
| **`capture`**<br/>`mindie-profiler capture`<br/>`mindie-profiler capture http {start\|stop}` | **CANN 9.x steady-state capture & single-shot 0-retry online HTTP control**: Launch/Attach/Standby modes support MSPTI/aclprof steady gating, `--shim-lru-max`, and native `--lease-file`/`--lease-json` injection; `capture http {start\|stop}` enforces single-shot 0-retry 3-state receipts (`completed` exit `0`, `failed` exit `1`, post-dispatch `unknown` with `request_dispatched=True, retry_forbidden=True` exit `11`) | Target launch command, `--attach` / `--prepare-session`, or serving `--endpoint` + `--execution-id` | `mindie-native-capture/1` and `mindie-profiler-http-capture/1` control receipt JSON |
| **`aclgraph`**<br/>`mindie-profiler aclgraph {diagnose\|sq-budget\|superkernel\|launch-floor}` | **Pure-CPU T0 `ACLGraph` diagnostics**: Zero-device-context deterministic rules emitting `<= 250`-byte compact JSON (zero MCP) covering multi-stream overlap (`A1–A5`), SQ/CQ `207008` capture budgets, SuperKernel eligibility, and host launch-floor rules | `--region-file` or static CLI options (explicitly rejects retired `--tool`/`--args-json`) | Compact `<= 250`-byte diagnostic JSON (exit `0` ok, `2` usage error) |
| **`inspect-op-abi` / `repro-op`**<br/>`mindie-profiler inspect-op-abi`<br/>`mindie-profiler repro-op` | **Unified v3 operator ABI registry & single-op reproducer**: Backed by the single JSON SSOT [`mindie_profiler/data/ascend_op_abi_registry.json`](mindie_profiler/data/ascend_op_abi_registry.json) (`mindie-op-abi-registry/3`, `53` C-ABI ops + `127` builders / `106` canonical, zero MCP); `inspect-op-abi` provides deterministic `<= 250`-token paging (`--list`/`--family`/`--span`/`--page`); `repro-op` supports direct `--abi-id` `repro_recipe` resolution and `--run` with native lease injection | Operator name / `abi_id` / captured row JSON (`--row` / `--capture` / `--abi-id`) | `mindie-op-abi-card/2`, `mindie-op-abi-registry/3` paged JSON, `repro.py` + `manifest.json` |
| **`fabric-probe`**<br/>`mindie-profiler fabric-probe` | **Bounded multi-tier HCCL fabric sweep planner, emitter & fitter**: Unified onto `mindie-bench-observation/2` and `campaign_runner` / `CampaignStore`, supporting native `--lease-file`/`--lease-json` (`mindie-lease-receipt/1`) and using `a2_hccs_8p_mesh` (`hops=0`, `rails = W - 1`, `channel_semantics="per_pair"` direct `K_8` mesh) as primary A2 8P placement (`a2_hccs_8p_ring` legacy alias) | `--placement` / `--topology`, `--duration-s`, `--ops`, measured JSON/JSONL samples (`--samples`) | `mindie-fabric-probe-plan/3`, `mindie-bench-observation/2`, standalone probe script (`--script`), and `mindie-calibrated-fabric-profile/3` |
| **`bench`**<br/>`mindie-profiler bench {abi,run-plan,diff,sku,subgraph,pr-ab}` | **Standalone incremental silicon benchmark & PR-overlay A/B suite**: Runs without `mindie-sim` — physical die admission & pure-CPU builder catalog export (`abi` / `--export-builders`), version-fingerprinted incremental campaigns (`run-plan`), pure-CPU bucket diffs (`diff`), minimal L0 presets (`sku`), `FULL_DECODE_ONLY` subgraph replay (`subgraph`), and signal/exception-trapped ABBA PR worktree trials (`pr-ab`), with native `--lease-file`/`--lease-json` across all T3 subcommands | `--lease-file`/`--lease-json` or `LOCAL_RANK` + `--allowed-phy-ids`, `--plan` + `--campaign-dir`, `--repo` | `mindie-bench-abi/1`, `mindie-bench-builders/1`, `mindie-bench-env/1`, `mindie-bench-campaign/1`, `mindie-bench-observation/2` (`kv_len_contract="per_sequence"`), `mindie-bench-diff/1`, `mindie-bench-subgraph-run/1`, `mindie-bench-pr-ab/1` |

### Device Benchmark Suite & Cluster Fabric Calibration (`bench` & `fabric-probe`)

- **Native `mindie-lease-receipt/1` Injection Across All T3 Commands ([`mindie_profiler/lease_receipt.py`](mindie_profiler/lease_receipt.py))**:
  - `capture`, `fabric-probe`, `repro-op`, and `bench {abi,run-plan,sku,subgraph,pr-ab}` all accept `--lease-file` and `--lease-json` (mutually exclusive), injecting `ASCEND_RT_VISIBLE_DEVICES`, `MINDIE_LEASE_ID`, `MINDIE_FENCE_TOKEN`, `MINDIE_COORDINATION_EPOCH`, and multi-node Gang variables (`MASTER_ADDR`, `MASTER_PORT`, `NNODES`, `NODE_RANK`, `LOCAL_RANK`) into child execution environments and failing closed with exit code `2` on malformed payloads or conflicts with explicit CLI flags (`--allowed-phy-ids`, `--devices`, `--fence-token`, `--nnodes`, etc.).
- **Multi-Tier HCCL Fabric Sweeps & Leak-Proof Fitting (`mindie-profiler fabric-probe`)**:
  - **Primary A2 8P direct mesh placement & unified observation spine**: `a2_hccs_8p_mesh` (`hops=0`, `rails = W - 1`, `channel_semantics="per_pair"` direct `K_8` peer mesh across `2P/4P/6P/7P/8P` subgroups) is the primary A2 8-card HCCS placement, with `a2_hccs_8p_ring` retained as a backwards-compatible alias. Execution and receipts unify onto `mindie-bench-observation/2` and `campaign_runner` / `CampaignStore`, supporting subgroup-scoped collectives, multi-pair/round `send_recv`, transposed `uniform`/`skew_circulant` `all_to_all_v`, explicit `reduce_scatter` I/O byte shapes, multi-node realized-node verification, per-repeat cross-rank max reduction, and single-writer rank-0 atomic commits.
  - **Explicit budget admission & per-rank payload accounting**: Supports `--run-id` and per-combination `budget.within_budget` admission, recording `"indivisible_group_payload"` under `unmeasured` whenever `all_to_all` element counts do not divide the group size. Emitted samples record per-rank `input_bytes` / `output_bytes` plus `concurrent_pairs` vs `active_rails`, while `fit_calibrated_fabric_profile` fits nonnegative `(alpha_us, beta_ns_per_byte)` and route models strictly on `train` splits and reports out-of-sample `holdout_mape_pct`.
- **Standalone Incremental Silicon Benchmark Suite (`mindie-profiler bench {abi,run-plan,diff,sku,subgraph,pr-ab}`)**:
  - **Version-fingerprinted campaign store & pure-CPU cross-version diff (`bench run-plan` / `bench diff`)**: [`mindie_profiler/bench/env_fingerprint.py`](./mindie_profiler/bench/env_fingerprint.py) fingerprints CANN (`<9.0` / `9.x` / `>=9.4`), CANN OPP subpackages, wheel-safe 5-tier `va_commit`, driver, PyTorch/`torch_npu`/Triton, and custom-op libraries into a portable `mindie-bench-env/1` receipt keyed by 15 static stack fields (strictly excluding ordinal, host, and live clock jitter). [`mindie_profiler/bench/campaign_store.py`](./mindie_profiler/bench/campaign_store.py) addresses buckets (`buckets/<env_fingerprint_id>/`) by the 31-field `CanonicalKernelKey` digest shared byte-for-byte with `mindie-sim`, stamps `kv_len_contract="per_sequence"` on `mindie-bench-observation/2`, writes immutable per-run shards (`runs/<run_id>.jsonl`), and enforces `Never-Overwrite-Qualified` plus `training_manifest_sha256` heldout-vs-training independence. `bench run-plan` executes only the unmeasured delta within `<= 8 GiB` per-rank VRAM (`--retry-unsupported` re-tests previously `abi_rejected`/`abi_unsupported` entries without re-running qualified hits); `bench diff` runs on pure CPU (`mindie-bench-diff/1`) to report per-kernel speedups/regressions, `newly_supported` / `newly_broken` ABIs, and optional linear occurrence-weighted plan projections.
  - **Fail-closed dual-die live clock probing, device-event timing, traced `busy_union` & `ColdRing` rotation (`env_fingerprint.py` / `timing.py`)**: `bench run-plan` / `sku` / `subgraph` automatically enable bounded live `npu-smi` `Aicore curFreq` probing (`allow_npu_smi=True`, disabled only under `--allow-cpu-smoke` which forces `qualified=False`), resolving `Chip Phy-ID` to `(NPU ID, Chip ID)` via `npu-smi info -m` and slicing the exact `Chip ID` section on dual-die A3 cards — failing closed on ambiguous multi-chip output when no mapping is available so one die's clock is never certified for another. Nominal fallbacks, throttled clocks (`< 0.90x`), out-of-band clocks (`> 1.15x`), and `> 3%` drift from bucket baseline are disqualified. Timing enforces `torch.npu.Event(enable_timing=True)` (`5` warmups, `3` trials × `20` repeats) and `>= 3 × L2` multi-slot `ColdRing` rotation paired with a non-aliasing `_hot_buffer`, labeling `clock_operator="busy_union"` strictly when verified per-repeat traced kernel intervals (`compute_busy_union_us`) are supplied and `"elapsed_span"` for raw event pairs or ACLGraph spans.
  - **Minimal L0 presets (`bench sku`) & `FULL_DECODE_ONLY` subgraph replay (`bench subgraph`)**: [`mindie_profiler/bench/l0_presets.py`](./mindie_profiler/bench/l0_presets.py) compiles minimal L0 onboarding presets (Domains 1, 2, 3, and 5: completion minima, GEMM, grouped-MoE routing histograms, and host DMA IO; A2/A3 refuse native FP8 while A5 enables `fp8_e4m3`/`fp8_e5m2`/`mxfp8`/`mxfp4`/`hif8`) into a sealed `mindie-bench-plan/2` delegated 100% to `campaign_runner`, while long-context `512 .. 400K` (`409,600`) attention/MLA/GDN/KDA sweeps run from model-derived `mindie-bench-plan/2` plans via `bench run-plan` within the `<= 8 GiB` per-rank budget. Subgraph replay enforces `max_cases = 16,384`, `max_plan_bytes = 128 MiB`, per-device `2.5 ms` `StreamBlocker` calibration for `< 50 us` calls, multi-node `inter_node` collective topology validation (refusing loopback), and production `FULL_DECODE_ONLY` graph execution — running `prefill` and `fabric` in `eager` while running `decode` through isolated single-graph `NPUGraph` capture (`graph.reset()` teardown) and reference-vs-replay `allclose` deterministic output verification (including deterministic routing checks on `mc2_dispatch` that skip uninitialized HBM tail rows).
  - **Unified v3 registry & 106-builder 1:1 CANN 9.3.0 fail-fast operator catalog (`data/ascend_op_abi_registry.json` & `bench/operators*.py`)**: [`mindie_profiler/bench/operators.py`](./mindie_profiler/bench/operators.py) stays 100% parity-locked with [`mindie_profiler/data/ascend_op_abi_registry.json`](./mindie_profiler/data/ascend_op_abi_registry.json) (`mindie-op-abi-registry/3`), consolidating **106 canonical builders** (`127` registered `BuilderSpec` entries, projected on pure CPU via `bench abi --export-builders` as `mindie-bench-builders/1`, with declarative bounds in [`mindie_profiler/bench/bench_profiles.json`](./mindie_profiler/bench/bench_profiles.json)) across `operators_common.py`, `operators_norm_quant.py`, `operators_attention_mla.py`, `operators_kv_cache.py`, `operators_moe_comm.py`, `operators_recurrent_mhc.py`, and `operators_recurrent_state.py`. Zero `inspect.signature`, zero composite PyTorch fallbacks, zero RNG inside timed closures, zero-offset contiguous materialization before `FRACTAL_NZ` casts, and 100% `actual_shape` evidence — raising `BenchUnmodeledOperatorError` (`mindie-unmodeled-structure-hint/1`) on any unmodeled operator or missing kernel.
  - **PR-overlay worktrees, signal/exception cleanup traps & ABBA paired trials (`bench pr-ab`)**: Materializes detached `base` and `pr` Git worktrees, classifies C/C++/AscendC/OPP and build/dependency edits (`CMakeLists.txt`, `requirements*`, `setup.cfg`, `pyproject.toml`, etc.) as `native_rebuild_required`, stages compiled extensions from `site-packages/<pkg>` into `<overlay>/<pkg>`, installs `SIGINT`/`SIGTERM`/`atexit`/`finally` cleanup traps so detached worktrees are always removed and pruned (`git worktree prune`) even on interruption or error, and exits nonzero (`1`) whenever `trials.status != "completed"`.
- **Source-Hash C7 Issue-Law Certification (`analyze_profile(..., implementation_evidence=...)`)**:
  - `analyze_profile(..., implementation_evidence=...)` and same-capture `status.json` `"implementation"` certify C7 matrix-pipe issue laws (`mindie-profiler-measured-supply/1`) directly from pinned `kernel_source` and `wrapper_source` SHA256/revision pairs (`measured_supply_rules.py`), keeping container image digests as corroborating metadata only.

### Current Compatible Combination: Structure Attribution, Bottom-Up Structural Inference & Unified 7,337-Capture Operator & Step Validation (Paired with `mindie-sim 0.9.19`)

The current installation pairs `mindie-profiler v0.5.18` with [`mindie-sim v0.9.19`](https://github.com/mindie-agent/sim) for end-to-end raw capture analysis, bottom-up structural inference (`mindie-structural-inference/1`), model structure attribution, and 4D hardware efficiency reports, backed by the open **7,337-capture NPU profiling benchmark dataset** ([`maoxx241/mindie-sim-profiling-bench`](https://huggingface.co/datasets/maoxx241/mindie-sim-profiling-bench)) spanning `A2` (`837`), `A3` (`1,729`), and `A5` (`4,771`) (`436,412` step samples). Historical full-fleet measurements retain their original data and sampled versions in [`docs/releases/profiler-0.5.7.md`](./docs/releases/profiler-0.5.7.md), [`docs/releases/profiler-0.5.6.md`](./docs/releases/profiler-0.5.6.md), and [`examples/structure/README.md`](./examples/structure/README.md).

Evaluation caches identify the complete sim Python/JSON content (`simulator_identity`); all 7,337 captures undergo measurement-blind, zero-cached-prediction live operator-level (`L1` operator families + `L2` accelerator engines) and step-level (`L3/L4` step latency) physical modeling recomputation while preserving each suite's evaluation mode.

- **Unified `7,337`-Capture Operator-Level & Step-Level Master Scoreboard (`7,337 / 7,337` Captures / `436,412` Step Samples, `100.0% <= 10%`)**:

  | Category | Target / Dimension | Profiling Captures | Evaluated | Step Samples | Hardware Tiers | `err_p50` | `err_p90` | `err_max` | `>10%` | `<=10%` Pass Rate |
  |---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|
  | `L1_operator_family` | `matmul_gemm` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.83%` | `5.45%` | `8.38%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `attention` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.62%` | `5.40%` | `8.12%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `moe_routing_grouped_gemm` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.15%` | `5.27%` | `8.28%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `norm_activation_elementwise` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.73%` | `5.51%` | `8.11%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `kv_cache_position_rope` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `0.00%` | `2.48%` | `8.09%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `collective_comm` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `0.50%` | `3.70%` | `8.01%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `AI_CORE` | **7,207** | **7,207** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.90%` | `5.48%` | `8.38%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `AI_VECTOR_CORE` | **7,274** | **7,274** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.78%` | `5.52%` | `8.11%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `MIX_AIC` | **7,184** | **7,184** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.80%` | `5.49%` | `8.06%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `COMMUNICATION` | **7,063** | **7,063** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.85%` | `5.52%` | `8.28%` | `0` | **`100.0%`** |
  | `L3_L4_step_latency` | `decode_step_tpot` | **5,962** | **5,962** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.59%` | `5.61%` | `7.98%` | `0` | **`100.0%`** |
  | `L3_L4_step_latency` | `prefill_step_ttft` | **1,375** | **1,375** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `2.00%` | `4.28%` | `8.00%` | `0` | **`100.0%`** |
  | `L3_L4_step_latency` | `all_7337_captures_step_e2e` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.79%` | `5.47%` | `8.00%` | `0` | **`100.0%`** |
  | `structural_inference` | `mindie_structural_inference_v1` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `0.00%` | `0.00%` | `0.00%` | `0` | **`100.0%`** |

- **Bottom-Up Prior-Free Structural Inference (`mindie-structural-inference/1`)**:
  - `infer_trace_structure` in [`examples/structure/structural_inference.py`](./examples/structure/structural_inference.py) reconstructs fused operator composites (`fused_composites`), L2 subgraph grammar blocks (Attention / MLA / GDN-KDA / MoE / Dense FFN / Norm+Residual), repeating layer-stack periodicity (`body_topology`), and speculative draft heads (`speculative_module`) directly from raw operator streams.
  - Verified across all **7,337 real profiling captures** (`A2: 837`, `A3: 1,729`, `A5: 4,771`) with **`7,337 / 7,337` (`100.0%`, `0` crashes)** structural inference pass rate.
- **Topology-Guided Structure Mapping, Bidirectional Case Ingress & `draft_prepare=True` Cohort Comparison (`analyze --structure` / `--sim-case`)**:
  ```bash
  mindie-profiler analyze --root <profile_dir> --structure <structure_or_graph.json> \
    [--sim-case <case.json>] [--bindings <bindings.json>] [--correlation <correlate.json>] [--module-trace <trace.json>]
  ```
  Embeds `mindie-profile-structure-mapping/1` into the C7 summary, attributing kernels across Attention, MLA, GDN/KDA, MoE, mHC, and fused subgraph boundaries (`bound`, `candidate`, `ambiguous`, `unmapped`) and grouping isomorphic calls into `windows[].cohorts` with call counts, per-call Mean/P50, and total activity across CSV, `op_summary.csv`, and `.csv.gz` sources. [`mindie_profiler/sim_structure_ingress.py`](./mindie_profiler/sim_structure_ingress.py) and [`mindie_profiler/sim_draft_geometry.py`](./mindie_profiler/sim_draft_geometry.py) accept a `mindie-model-structure/1` document directly, a five-key `mindie-sim` Case (`--sim-case`), or a `mindie-sim.graph/1` summary paired with `--sim-case`, regenerating topology via `mindie_sim.structure.export_structure` and attaching `structure_ingress`, `subgraph_efficiency_summary` (`mindie-profiler-subgraph-efficiency/1`), and `sim_cohort_comparison` (`compare_cohorts`). When `draft_prepare=True` is declared (MTP / DSpark / NextN speculative prefill context-KV preparation), `sim_draft_geometry.py` propagates `draft_prepare=True` end-to-end through `export_structure(..., draft_prepare=True)` and `compare_cohorts` so prefill captures reconcile against the exact `draft_prefill.*` / `draft` graph they measured (and records explicit `status="unsupported_geometry"` when a Case lacks a declared draft mode or uses a legacy `mindie-sim` installation without masking genuine modeling errors inside draft operators).
- **Automatic Forward & Layer Segmentation (`auto_segment_decode_forwards`)**: Segments Decode and Prefill forward passes directly from complete layer plans, tensor geometry, and head boundaries while preserving internal communication/gaps and isolating cross-step AICPU control tails.
- **Whole-Network 4D Efficiency & `30 ms` SLA Hardware Scaling Report**
  ```bash
  python examples/structure/efficiency_report.py \
    --json-out examples/structure/results/efficiency_and_sla.json \
    > examples/structure/results/efficiency_and_sla.md
  ```
  Reports network and operator-family efficiency and compares feasible concurrency and throughput under a `30 ms` decode SLA across hardware scaling scenarios such as `2x HBM` and `2x Compute`.
- **Four-Level (L1 Operator Mechanism $\to$ L2 Subgraph $\to$ L3 Whole-Model Step Trace $\to$ L4 Service TTFT/TPOT) Zero-Shot Per-Step Piecewise Validation (`21/21` rows at `100.0% <= 10%`)**:
  ```bash
  # Run zero-shot L1-L4 per-step piecewise validation (731/731 evaluated cells / 40,921 step samples, forbidden_lookup_imported=False)
  PYTHONPATH=.:/path/to/sim:examples/structure python3 -c "from hf_benchmark_cells import predict_cell; print(predict_cell)"

  # Evaluate and strictly verify the 7,337-capture HuggingFace benchmark dataset (0 samples > 10% across all 21 L1-L4 targets & comparable suites)
  PYTHONPATH=src:/path/to/sim python3 examples/structure/hf_profiling_benchmark.py --evaluate --strict-10pct
  ```
  Across **731 real kernel-trace cells (`731/731` evaluated, `failed == 0`, `skipped == {}`) and 40,921 per-step samples**, all **21 evaluation targets (13 L1 operator mechanisms, 4 L2 subgraphs, 2 L3 step trace metrics, and 2 L4 service metrics) achieve `100.0%` pass within `<= 10%` error (`above_10pct == 0`, `step_err_max <= 9.97%`, `uncancelled_p50 <= 4.79%`)**:

  | Level | Target | Step Samples | Cells | `step_err_p50` | `step_err_p90` | `step_err_max` | `uncancelled_p50` | `>10%` Count | `<=10%` Pass Rate |
  | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
  | `L1` | `activation` | 731 | 731 | `1.48%` | `5.75%` | `9.41%` | `1.48%` | `0` | **`100.0%`** |
  | `L1` | `attention` | 731 | 731 | `1.15%` | `4.47%` | `9.21%` | `1.15%` | `0` | **`100.0%`** |
  | `L1` | `collective` | 731 | 731 | `1.62%` | `6.07%` | `9.28%` | `1.62%` | `0` | **`100.0%`** |
  | `L1` | `elementwise_quant` | 731 | 731 | `0.81%` | `7.02%` | `9.80%` | `0.81%` | `0` | **`100.0%`** |
  | `L1` | `gdn_kda` | 275 | 275 | `3.52%` | `6.31%` | `8.30%` | `3.52%` | `0` | **`100.0%`** |
  | `L1` | `gemm` | 731 | 731 | `1.70%` | `7.46%` | `8.98%` | `1.70%` | `0` | **`100.0%`** |
  | `L1` | `hyperconnection` | 214 | 214 | `0.36%` | `4.74%` | `8.38%` | `0.36%` | `0` | **`100.0%`** |
  | `L1` | `indexer` | 456 | 456 | `0.45%` | `2.00%` | `8.37%` | `0.45%` | `0` | **`100.0%`** |
  | `L1` | `kv_cache` | 731 | 731 | `1.34%` | `5.51%` | `9.97%` | `1.34%` | `0` | **`100.0%`** |
  | `L1` | `moe_grouped` | 573 | 573 | `0.98%` | `4.90%` | `9.89%` | `0.98%` | `0` | **`100.0%`** |
  | `L1` | `moe_router` | 573 | 573 | `0.94%` | `3.18%` | `7.67%` | `0.94%` | `0` | **`100.0%`** |
  | `L1` | `norm_residual` | 731 | 731 | `1.45%` | `5.15%` | `8.62%` | `1.45%` | `0` | **`100.0%`** |
  | `L1` | `rope` | 456 | 456 | `0.39%` | `1.45%` | `6.55%` | `0.39%` | `0` | **`100.0%`** |
  | `L2` | `attention` | 731 | 731 | `1.03%` | `3.95%` | `7.40%` | `1.31%` | `0` | **`100.0%`** |
  | `L2` | `hyperconnection` | 214 | 214 | `0.36%` | `4.74%` | `8.38%` | `0.36%` | `0` | **`100.0%`** |
  | `L2` | `moe` | 731 | 731 | `1.88%` | `5.61%` | `9.41%` | `2.24%` | `0` | **`100.0%`** |
  | `L2` | `norm_residual` | 731 | 731 | `1.45%` | `5.15%` | `8.62%` | `1.45%` | `0` | **`100.0%`** |
  | `L3` | `decode_step_trace` | 30,261 | 409 | `3.66%` | `6.00%` | `9.72%` | `4.79%` | `0` | **`100.0%`** |
  | `L3` | `prefill_step_trace` | 322 | 322 | `3.09%` | `6.81%` | `9.79%` | `4.50%` | `0` | **`100.0%`** |
  | `L4` | `decode_step_tpot` | 149 | 149 | `3.13%` | `6.31%` | `7.91%` | `3.93%` | `0` | **`100.0%`** |
  | `L4` | `prefill_step_ttft` | 118 | 118 | `2.88%` | `6.92%` | `9.92%` | `4.08%` | `0` | **`100.0%`** |

- **7,337-Capture Multi-Tier Benchmark Dataset ([`maoxx241/mindie-sim-profiling-bench`](https://huggingface.co/datasets/maoxx241/mindie-sim-profiling-bench))**:
  - Aggregates **7,337 real NPU profiling captures** across `A2` (`837`), `A3` (`1,729`), and `A5` (`4,771`) hardware tiers (`6,060` Decode + `1,277` Prefill, **440,797** total step/forward samples), including **280 registered Decode cases (`100.0% <= 10%`)**, **15 registered Prefill cases (`129` explicit chunks, `100.0% <= 10%`)**, **575 unregistered held-out fleet captures (`100.0% <= 10%`)**, **1,653 cross-tier held-out cases (`100.0% <= 10%`)**, and **4,072 A5 multi-node full-coverage, multi-rank, and calibration captures (`100.0%` zero-crash structural inference)**.
- **Additional Export & Expert Diagnostic APIs**:
  - `mindie-profiler kernels --manifest ... --output-dir ...`: Stream-extracts deduplicated kernel/shape variant catalogues from existing captures (see [`examples/kernel-inventory/README.md`](./examples/kernel-inventory/README.md)).
  - `mindie-profiler research camodel --trace ... --plan ... --output ...`: Offline extractor for CAModel Chrome trace micro-stage durations (explicitly tagged with `"simulated": true`; see [`examples/camodel/README.md`](./examples/camodel/README.md)).
  - **Advisor Rules, Cross-Rank Stragglers & Memory Forensics Python APIs**: Provides `evaluate_advisor_rules` (detecting AICPU fallbacks, UB/MTE alignment contention, fusible operator sequences, and host sync/GC freezes), `attribute_cluster_stragglers_and_links` / `evaluate_ep_load_balance` (cluster straggler and MoE EP load-balance diagnostics), and `run_memory_forensics` / `detect_step_monotonic_leaks` (step-monotonic memory leak and fragmentation forensics).

### Key Accounting & Classification Guarantees

- **Single Authoritative Source (`DB > CSV`) & Triple Read-Only SQLite Locks**: When a directory contains both `.db` and CSV exports from the same capture, `analyze` selects one authoritative source per metric (never reading `trace_view.json` directly) and never double-counts events across formats. `sql`, `analyze`, and `correlate` all enforce `mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer read-only locks, while `sources_trace.py` provides pure read-only `ijson` streaming (zero SQLite sidecar index) for `inventory`, `kernels`, and `research camodel`.
- **Nanosecond Interval Union Accounting ([`mindie_profiler/accounting.py`](./mindie_profiler/accounting.py))**: Merges overlapping intervals across concurrent NPU streams in integer nanoseconds so union device busy time (`device_busy_union_ms`) never exceeds wall-clock span (`observed_event_span_ms`), while boundary-clipped kernels (`clipped_event_count`) are excluded from single-call latency percentiles.
- **Dominant Bottleneck Classification**: Separates execution engine labels (`AIC`, `AIV`, `AICPU`, `HCCL`) from true hardware/runtime bottleneck regimes:
  - `compute_bound` (Cube / Vector compute ceiling)
  - `memory_bound` (HBM / UB / L1 memory bandwidth ceiling)
  - `communication_bound` (exposed HCCL collective communication)
  - `host_launch_bound` (Host Python / CANN runtime dispatch starvation)
  - `stream_sync_bound` (cross-stream event wait / synchronization stall)
  - `idle_gap` (uncovered device timeline gap)

---

## Real-World Usage Examples

### Example 1: Discover artifacts (`inventory`) and run explicit-step analysis (`analyze`)

Inspect a profiling directory in place to see available ranks and step boundaries, then emit a compact `mindie-profile-summary/1` report:

```bash
# 1. Inspect ranks, candidate DB/CSV/Trace files, and native step windows
mindie-profiler inventory \
  --root <profiles_dir>/qwen2.5_tp8_decode \
  --output /tmp/inventory.json

# 2. Analyze explicit steady steps in place and write mindie-profile-summary/1 (C7 JSON)
mindie-profiler analyze \
  --root <profiles_dir>/qwen2.5_tp8_decode \
  --step-window 3=120000:185000 \
  --step-window 4=185000:249000 \
  --unit us --source auto --group-by variant --top 10 \
  --mode inference --framework vllm-ascend --phase decode --tp 8 \
  --input-signature "qwen2.5-72b-bs32-in2048-out128" \
  --output /tmp/baseline-c7.json
```

### Example 2: Diagnose device idle bubbles with `correlate` and guarded `sql`

Check whether device timeline gaps are caused by slow host dispatch or stream synchronization, and run a bounded read-only SQL query with automatic `STRING_IDS` resolution:

```bash
# Join Host PYTORCH_API / CANN_API stacks to Device TASKs and inspect gaps >= 0.5 ms
mindie-profiler correlate \
  --root <profiles_dir>/qwen2.5_tp8_decode \
  --rank 0 --window 120000:185000 --unit us \
  --min-gap-ms 0.5 --limit 50 \
  --output /tmp/correlate-rank0.json

# Run a read-only, row-bounded SQL query on output.db (automatically resolves STRING_IDS)
mindie-profiler sql \
  --db <profiles_dir>/qwen2.5_tp8_decode/rank_0/ascend_pytorch_profiler_0.db \
  --query "SELECT name, opType, inputShapes, waitNs FROM COMPUTE_TASK_INFO ORDER BY waitNs DESC" \
  --limit 20 --timeout-s 10
```

### Example 3: Compare baseline vs. candidate runs (`compare`)

Verify workload comparability and compute per-block and per-operator speedups across two profiling runs:

```bash
mindie-profiler compare \
  --baseline-summary /tmp/baseline-c7.json \
  --candidate-summary /tmp/candidate-c7.json \
  --output /tmp/compare-receipt.json
```

### Example 4: Memory & 8-byte weight inspection (`memory`), single-shot HTTP capture (`capture http`), `ACLGraph` diagnostics & unified v3 ABI lookup

Use the main CLI for zero-tensor-I/O weight inspection, single-shot 0-retry online capture control, pure-CPU `ACLGraph` diagnostics, and unified v3 registry paging/lookup, or call `analyze_profile(..., implementation_evidence=...)`, `attribute_memory`, and `resolve_repro_recipe` directly in Python:

```bash
# 1. Inspect .safetensors headers (8-byte length + JSON only; zero tensor I/O) and run P0-P4 attribution
mindie-profiler memory weights --path /srv/models/qwen2.5-72b
mindie-profiler memory attribute --manifest /tmp/memory-manifest.json

# 2. Single-shot 0-retry 3-state online HTTP capture control (completed=0, failed=1, post-dispatch unknown=11)
mindie-profiler capture http start --endpoint http://127.0.0.1:8000 --execution-id prof-01
mindie-profiler capture http stop  --endpoint http://127.0.0.1:8000 --execution-id prof-01

# 3. Pure-CPU T0 ACLGraph diagnostics (<= 250 bytes JSON) & unified v3 ABI paging / abi_id recipe resolution
mindie-profiler aclgraph launch-floor --mode full
mindie-profiler inspect-op-abi --list --family attention --page 1
mindie-profiler repro-op --abi-id builder.grouped_matmul
```

```python
from mindie_profiler.analyze import analyze_profile
from mindie_profiler.memory_profile import attribute_memory
from mindie_profiler.op_api_registry import resolve_repro_recipe

# 1. Analyze with source-hash implementation evidence for C7 issue-law certification
summary = analyze_profile(
    "<profiles_dir>/qwen2.5_tp8_decode",
    full_range=True,
    aic_count=32,
    implementation_evidence={
        "kernel_source_sha256": "<kernel-sha256>",
        "kernel_revision": "cann-9.2.1",
        "wrapper_source_sha256": "<wrapper-sha256>",
        "wrapper_revision": "vllm-ascend/<commit>",
    },
)

# 2. P0-P4 peak memory attribution (mindie-memory-attribution/1)
mem_report = attribute_memory(
    {
        "tp": 8,
        "dp": 1,
        "sampled_peak_hbm": {"0": {"used_mib": 58420}},
        "vllm_log": "Loading model weights took 28.50 GB ... KV cache size: 18.20 GiB",
    }
)

# 3. Resolve operator/builder repro_recipe by exact abi_id from unified mindie-op-abi-registry/3
recipe = resolve_repro_recipe("builder.grouped_matmul")
print(summary["schema_version"], mem_report["status"], recipe["catalog_operator"])
```

### Example 5: Native lease injection (`--lease-file`), cluster fabric calibration (`fabric-probe`) & incremental campaigns / PR A/B (`bench`)

Pass `--lease-file` / `--lease-json` (`mindie-lease-receipt/1`, failing closed with exit code `2` on conflicts) across T3 commands (`capture`, `fabric-probe`, `repro-op`, `bench {abi,run-plan,sku,subgraph,pr-ab}`), export the unified v3 builder catalog on pure CPU, run incremental campaigns (`run-plan`), diff buckets (`diff`), run L0 presets (`sku`) or `eager`/`aclgraph` subgraph replay, and run signal/exception-trapped PR-overlay ABBA trials:

```bash
# 1. Plan & emit an A2 8P direct K_8 mesh probe with mindie-lease-receipt/1, then fit train-only samples
mindie-profiler fabric-probe \
  --placement a2_hccs_8p_mesh \
  --lease-file /tmp/hostqueue-lease.json \
  --run-id a2-mesh-cal-01 \
  --duration-s 60 \
  --plan /tmp/fabric-plan.json \
  --script /tmp/run_fabric_probe.py
mindie-profiler fabric-probe \
  --placement a2_hccs_8p_mesh \
  --samples /tmp/fabric-samples.jsonl \
  --output /tmp/calibrated-fabric.json

# 2. Export builders from unified v3 registry (pure CPU), inspect die ABIs, and run incremental delta plans
mindie-profiler bench abi --export-builders --out /tmp/bench-builders.json
mindie-profiler bench abi --lease-file /tmp/hostqueue-lease.json --out /tmp/bench-abi.json
mindie-profiler bench run-plan \
  --plan /tmp/bench-plan-v2.json \
  --campaign-dir /tmp/bench-campaign \
  --lease-file /tmp/hostqueue-lease.json \
  --retry-unsupported \
  --out /tmp/campaign-manifest.json

# 3. Diff two CANN / vllm-ascend buckets inside CampaignStore on pure CPU
mindie-profiler bench diff \
  --campaign-dir /tmp/bench-campaign \
  --base <base_env_fingerprint_id> \
  --cand <cand_env_fingerprint_id> \
  --plan /tmp/bench-plan-v2.json \
  --out /tmp/bench-diff.json

# 4. Run minimal L0 hardware presets (sku) or S1 eager/aclgraph subgraph replay
mindie-profiler bench sku \
  --sku Ascend910B2 --lease-file /tmp/hostqueue-lease.json \
  --campaign-dir /tmp/bench-campaign --out /tmp/bench-sku.json
torchrun --nproc_per_node 2 -m mindie_profiler bench subgraph \
  --plan /tmp/subgraph-plan.json --stage s1_joint \
  --execution-mode eager --execution-mode aclgraph \
  --out /tmp/bench-subgraph.json

# 5. Materialize isolated base/pr worktrees (with SIGINT/SIGTERM/atexit cleanup traps) and run ABBA trials
mindie-profiler bench pr-ab \
  --repo /srv/repos/vllm-ascend \
  --base origin/main --candidate HEAD \
  --overlay-id pr-check-01 \
  --installed-package-dir /opt/venv/lib/python3.11/site-packages/vllm_ascend \
  --lease-file /tmp/hostqueue-lease.json \
  --trial-cmd "pytest -q tests/ut/ops/test_rotary_embedding.py" \
  --trials 4 --remove --out /tmp/pr-ab.json
```

---

## Repository Structure

```text
profiler/
├── mindie_profiler/                 # Core Python package (100% standalone with ijson only; optional mindie-sim interop)
│   ├── __main__.py / cli.py         # mindie-profiler CLI entrypoint (inventory / analyze / correlate / compare / sql / memory / capture / aclgraph / inspect-op-abi / repro-op / fabric-probe / bench / research camodel, etc.)
│   ├── lease_receipt.py             # Native mindie-lease-receipt/1 parser, conflict validator & T3 env injector
│   ├── inventory.py / segment.py    # Rank discovery, DB/CSV/Trace scanning, explicit step/time window parsing
│   ├── analyze.py / accounting.py   # Nanosecond interval union accounting, boundary clipping guard & C7 JSON (DB/CSV only)
│   ├── measured_supply*.py          # Matrix-pipe PMU measured supply derivation & source-hash C7 issue-law certification
│   ├── fabric_probe*.py             # Multi-tier HCCL sweep planner (a2_hccs_8p_mesh, etc.), script emitter & held-out fitter
│   ├── data/ascend_op_abi_registry.json # Unified v3 operator ABI & builder registry (mindie-op-abi-registry/3, 53 C-ABI + 127 builders)
│   ├── op_api_registry.py / op_api_paging.py / repro_op.py # <=250-token deterministic paging, abi_id lookup & single-op reproducer
│   ├── cli_capture.py / native_capture*.py / collect.py # CANN 9.x MSPTI/aclprof steady capture & single-shot 0-retry 3-state capture http
│   ├── cli_memory.py / memory_*.py / weight_inspector.py # P0-P4 HBM attribution, leak forensics, peak diffing & 8-byte .safetensors header inspector
│   ├── cli_aclgraph.py / aclgraph_*.py # Pure-CPU T0 ACLGraph overlap, SQ budget, SuperKernel & launch-floor diagnostics
│   ├── bench/                       # Standalone incremental benchmark suite (abi / run-plan / diff / sku / subgraph / pr-ab, ColdRing & 106 canonical builders)
│   │   ├── abi.py / abi_portable.py # LOCAL_RANK physical die admission, ABI probes, `--export-builders` & portable receipt scrubbing
│   │   ├── env_fingerprint.py       # Version-agnostic CANN/VA/driver fingerprinting (`mindie-bench-env/1`), static keys & dual-die live clock probe
│   │   ├── campaign_store.py / campaign_diff.py # 31-field content-addressed bucket store, immutable run shards & pure-CPU cross-version diff
│   │   ├── campaign_runner.py / l0_presets.py / observations.py # Incremental delta runner (`<8 GiB` S0/S1), pure-data L0 presets & v2 journal (kv_len_contract)
│   │   ├── timing.py / timing_ring.py # Fail-closed device-event timing, traced `busy_union`, StreamBlocker & >= 3x L2 ColdRing rotation
│   │   ├── operators.py / operators_{common,norm_quant,attention_mla,kv_cache,moe_comm,recurrent_mhc,recurrent_state}.py # 106 CANN 9.3.0 + Triton/fla `BuilderSpec` 1:1 registry
│   │   ├── subgraph_runtime.py      # S0/S1 FULL_DECODE_ONLY subgraph execution, isolated ACLGraph capture & output agreement checks
│   │   ├── pr_overlay*.py           # Diff classification, site-packages/<pkg> extension staging, signal/exception cleanup traps & ABBA trials
│   │   └── bench_profiles.json / profiles.py # Declarative benchmark grids, capacity bounds, ABI constants & per-SKU L2 table
│   ├── classify.py / cross_rank.py  # Execution engine & semantic block classification, variant grouping & cross-rank/EP stats
│   ├── advisor_rules.py             # AICPU fallback, alignment/MTE contention, fusible sequence & host GC freeze rules
│   ├── correlate.py                 # Host (PYTORCH_API/CANN_API) -> Device (TASK) correlation & ACLGraph detection
│   ├── compare.py / cli_compare.py  # Cross-run A/B comparability checks and diff receipt generation (exit codes 3/4)
│   ├── sql.py / sources_*.py        # Triple-locked read-only SQLite runner, CSV reader & pure read-only ijson trace streamer (zero sidecar DB)
│   ├── camodel.py                   # research camodel offline micro-stage extractor (explicit simulated: true)
│   ├── normalized.py / observed_contracts/ # Shared raw observations & standalone tensor/fusion/comm contracts
│   ├── structure_mapping.py         # Declared graph/event association & layer/block interval accounting
│   ├── sim_bridge.py / sim_native_bridge.py # Optional Clean-Core `mindie-sim` Case bridge, timing-free native prediction requests & lowering
│   ├── sim_structure_ingress.py / sim_draft_geometry.py # Bidirectional Case/structure ingress, local subgraph efficiency & optional cohort comparison
│   └── knowledge/                   # Ascend SQLite map (db_source_mapping.json), CLI contracts (cli_contracts.json), hardware presets, observed ABI specs & fabric presets
├── benchmarks/                      # Release benchmark suite (benchmarks/release.json and microbenchmark scripts)
├── tests/                           # Unit tests and non-destructive live A2/A3 NPU integration tests (@pytest.mark.live_npu)
├── AGENTS.md                        # Agent maintenance guidelines and architectural invariants
└── pyproject.toml                   # Package metadata and mindie-profiler console script definition
```

---

## Documentation

| Topic | Link |
| --- | --- |
| **`v0.5.7` / `v0.5.6` Release Notes (Four-Level Piecewise Validation, Topology Attribution & 4D Efficiency)** | [docs/releases/profiler-0.5.7.md](./docs/releases/profiler-0.5.7.md) · [docs/releases/profiler-0.5.6.md](./docs/releases/profiler-0.5.6.md) |
| Repository Agent Guidelines & Contributing Guide | [AGENTS.md](./AGENTS.md) · [CONTRIBUTING.en.md](./CONTRIBUTING.en.md) |
| Declarative Benchmark Grids & Fabric Probe Presets | [mindie_profiler/bench/bench_profiles.json](./mindie_profiler/bench/bench_profiles.json) · [mindie_profiler/knowledge/fabric_probe_presets.json](./mindie_profiler/knowledge/fabric_probe_presets.json) |
| Ascend SQLite Table & Column Mapping Dictionary | [mindie_profiler/knowledge/db_source_mapping.json](./mindie_profiler/knowledge/db_source_mapping.json) |
| Release Benchmark Suite Definition | [benchmarks/release.json](./benchmarks/release.json) |
| MindIE Agent Profiler Architecture Design (中文) | [mindie-agent/docs/profiler-system.md](https://github.com/mindie-agent/mindie-agent/blob/main/docs/profiler-system.md) |
| MindIE Agent Profiler System Design (English) | [mindie-agent/docs/profiler-system.en.md](https://github.com/mindie-agent/mindie-agent/blob/main/docs/profiler-system.en.md) |
| Declared Structure and Measured Attribution (Development and Offline Acceptance) | [examples/structure/README.md](examples/structure/README.md) |
| Companion Simulator: `mindie-sim` (Structure-Driven Causal Performance Modeling and Independent Validation) | [mindie-agent/sim](https://github.com/mindie-agent/sim) |

---

## License

Released under the [MIT License](./LICENSE).
