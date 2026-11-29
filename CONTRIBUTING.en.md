# Contributing to `mindie-profiler`

[简体中文](CONTRIBUTING.md)

`mindie-profiler` (`mindie_profiler`, `requires-python >= 3.11`) owns controlled Ascend NPU profiling capture (CANN 9.x MSPTI/aclprof steady-state capture and single-shot 0-retry 3-state `capture http {start|stop}`), in-place read-only `msprof` SQLite/CSV analysis (triple read-only SQLite locks: `mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer), `memory {attribute|forensics|compare|weights}` (`P0–P4` HBM attribution, leak forensics, peak diffing, and zero-tensor-I/O 8-byte `.safetensors` header inspection), pure-CPU T0 `aclgraph {diagnose|sq-budget|superkernel|launch-floor}`, research-tagged `research camodel` (`simulated: true`), unified `mindie-op-abi-registry/3` C-ABI inspection & sanitized single-op reproducers (`inspect-op-abi` / `repro-op`), native `--lease-file`/`--lease-json` (`mindie-lease-receipt/1`) injection across T3 commands, cluster HCCL fabric calibration (`fabric-probe`), the standalone incremental silicon benchmark suite (`bench {abi,run-plan,diff,sku,subgraph,pr-ab}`), 3-state `mindie-model-structure/1` topology alignment, and read-only C7 measured-supply & native-call bridging to `mindie-sim` (`sim_bridge.py` / `sim_native_bridge.py`).

## 1. Flat Sibling & Linked-Worktree Workflow

Keep primary checkouts on clean `main` and develop inside an isolated linked worktree under `../.worktrees/`:

```bash
git -C ../profiler fetch origin
git -C ../profiler worktree add -b feat/<topic> ../.worktrees/profiler-<topic> origin/main
cd ../.worktrees/profiler-<topic>
```

## 2. Standalone Boundary & Fresh Upstream Truth

1. **Zero Reverse `mindie-sim` Dependency & Declarative Local Specs**:
   - `mindie-profiler` installs and runs standalone (`dependencies = ["ijson>=3.2,<4"]`; **never add a hard package dependency on `mindie-sim` or import private `mindie_sim.*` internals**). Ascend SKU hardware presets (`A2`, `A3` dual-Die, `A5` `Ascend950DT_*` / `Ascend950PR_9579` / `Ascend950PR_958b`) live declaratively in [`mindie_profiler/knowledge/ascend_hardware_presets.json`](mindie_profiler/knowledge/ascend_hardware_presets.json) (loaded lazily by `hardware_presets.py`), observed operator/tensor/structure contracts live in `mindie_profiler/observed_contracts/` backed by [`mindie_profiler/knowledge/observed_contract_specs.json`](mindie_profiler/knowledge/observed_contract_specs.json), and the sole unified operator C-ABI & bench-builder registry lives in [`mindie_profiler/data/ascend_op_abi_registry.json`](mindie_profiler/data/ascend_op_abi_registry.json) (`mindie-op-abi-registry/3`, zero MCP surface).
   - `tensor_contracts.py` and `structure_subgraphs.py` keep PEP 562 `__getattr__` lazy forwarding (retired thin forwarding shims removed) so `python -I` top-level imports remain lightweight and zero-device-context; optional public-API hooks (`mindie_sim.public`, `mindie_sim.structure`, `mindie_sim.model_catalog`, `mindie_sim.cohort_accuracy`, `mindie_sim.simulate_native_call`) activate only when `mindie-sim` is separately installed.
2. **Full-Stack Upstream Source Verification**:
   - Mount and verify the latest `HEAD` revision of the owning upstream repository across the Ascend stack (`vllm-ascend`, `cann-recipes-infer`, `MindIE-SD`, `cann/ops-transformer`, `cann/ops-nn`, `cann/catlass`, `fla-npu`, `flash-attn-npu`, `AscendC` / `Triton-Ascend`, `xllm` / `xllm-ops`, `torch-npu`) plus real captures before updating operator normalization, [`mindie_profiler/data/ascend_op_abi_registry.json`](mindie_profiler/data/ascend_op_abi_registry.json), or Advisor rules (e.g., match fused `MoeGatingTopK` / `MoeInitRoutingV3` before generic `topk`/`scatter`, require explicit `Step Start Time(us)` on CSV `--auto-step`, and certify C7 matrix-pipe issue laws in `measured_supply_rules.py` from `kernel_source` + `wrapper_source` hashes via `analyze_profile(..., implementation_evidence=...)` or same-capture `status.json` `"implementation"`, keeping image digests as corroborating metadata only).
3. **Declarative Benchmark Profiles, 1:1 Operator Builders, Lease Injection & Magic-Number Hygiene**:
   - Benchmark shape grids, capacity bounds, per-SKU L2 cache tables, and HCCL fabric route/placement presets live declaratively in [`mindie_profiler/bench/bench_profiles.json`](mindie_profiler/bench/bench_profiles.json) and [`mindie_profiler/knowledge/fabric_probe_presets.json`](mindie_profiler/knowledge/fabric_probe_presets.json) — **never hardcode grids or bounds in Python modules and mass-exempt them in [`scripts/magic_number_exceptions.json`](scripts/magic_number_exceptions.json)**.
   - [`mindie_profiler/bench/operators.py`](mindie_profiler/bench/operators.py) and `mindie_profiler/bench/operators_{common,norm_quant,attention_mla,kv_cache,moe_comm,recurrent_mhc,recurrent_state}.py` maintain 100% metadata parity with [`mindie_profiler/data/ascend_op_abi_registry.json`](mindie_profiler/data/ascend_op_abi_registry.json), enforcing a 106-canonical-builder (`127` registered specs, `CANONICAL_BUILDERS` / `BuilderSpec`) 1:1 fail-fast contract with zero `inspect.signature` calls, zero composite PyTorch fallbacks, zero `"unmapped_catalog_op"` placeholders, zero RNG inside timed closures, zero-offset contiguous materialization before `FRACTAL_NZ` casts, and 100% `actual_shape` evidence — raising `BenchUnmodeledOperatorError` with a `mindie-unmodeled-structure-hint/1` payload on any unmodeled operator or missing kernel. All T3 commands (`capture`, `fabric-probe`, `repro-op`, `bench {abi,run-plan,sku,subgraph,pr-ab}`) support native `--lease-file`/`--lease-json` (`mindie-lease-receipt/1`) via [`mindie_profiler/lease_receipt.py`](mindie_profiler/lease_receipt.py) with fail-closed exit code `2` on conflicts; `bench pr-ab` ([`mindie_profiler/bench/pr_overlay.py`](mindie_profiler/bench/pr_overlay.py)) installs `SIGINT`/`SIGTERM`/`atexit`/`finally` cleanup traps so detached worktrees never leak. Live clock probing ([`mindie_profiler/bench/env_fingerprint.py`](mindie_profiler/bench/env_fingerprint.py)) resolves dual-die A3 `(NPU ID, Chip ID)` via `npu-smi info -m` and fails closed on ambiguous multi-chip output; emitted benchmark receipts scrub all home-directory paths, host addresses, device-node paths, container registries, and image digests.

## 3. Local Setup & Test Isolation

All tests isolate temporary directories and host environment variables automatically via [`tests/conftest.py`](tests/conftest.py) and [`tests/temp_workspaces.py`](tests/temp_workspaces.py):

```bash
# 1. Verify Unix LF line endings and zero new magic-number debt
python3 .github/scripts/check_lf_eol.py
python3 -B scripts/check_no_magic_numbers.py \
  --root profiler=mindie_profiler \
  --baseline scripts/magic_number_baseline.json \
  --exceptions scripts/magic_number_exceptions.json

# 2. Run standalone Tier 0 + Tier 1 non-live-NPU tests (zero mindie-sim required)
pytest -q -n auto --dist worksteal -p no:cacheprovider -m "not live_npu"

# 3. Run Tier 2 non-destructive live NPU verification when connected to standing A2/A3/A5 hosts
pytest -q -m live_npu
```

## 4. Installed-Wheel Smoke Verification

Verify the built wheel outside the repository checkout so packaged JSON/C assets (`data/*.json`, `bench/*.json`, `knowledge/*.json`, `_cann9_capture_shim.c`, `_cann9_capture_mspti.h`) and entrypoints are checked without `PYTHONPATH=.`:

```bash
uv build
tmpdir="$(mktemp -d)"
uv venv "$tmpdir/venv"
uv pip install --python "$tmpdir/venv/bin/python" dist/*.whl
(cd "$tmpdir" && "$tmpdir/venv/bin/mindie-profiler" --version && "$tmpdir/venv/bin/mindie-profiler" --help && "$tmpdir/venv/bin/mindie-profiler" bench --help && "$tmpdir/venv/bin/mindie-profiler" fabric-probe --help)
rm -rf "$tmpdir"
```

## 5. Pull Request Checklist (`device-tool` Profile)

Every PR must complete [`.github/pull_request_template.md`](.github/pull_request_template.md) and pass `python3 .github/scripts/check_pr_checklist.py --profile device-tool`:

- `DEV-ZERO-CTX`: Offline analysis, `memory {attribute|forensics|compare|weights}` (8-byte `.safetensors` header with zero tensor I/O), T0 `aclgraph {diagnose|sq-budget|superkernel|launch-floor}`, `research camodel` (`simulated: true`), unified v3 `inspect-op-abi` (`<= 250`-token paging, zero MCP), `bench abi --export-builders`, `bench diff`, and optional `mindie-sim` bridge paths (`sim_bridge.py` / `sim_native_bridge.py`) never import `torch_npu` or allocate HBM on `Phy-ID 0`; the entire package keeps zero hard `mindie-sim` dependency and zero private `mindie_sim.*` imports.
- `DEV-READONLY-PATH`: Triple read-only SQLite locks (`mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer) across `sql`/`analyze`/`correlate` (`immutable=1` fallback restricted strictly to sealed sidecar-free `CANTOPEN`, never `SQLITE_BUSY`); `analyze` reads DB/CSV sources only (never `trace_view.json` directly), and `sources_trace.py` streams read-only without SQLite sidecars; `capture http {start|stop}` enforces single-shot 0-retry 3-state receipts (exit `11` on post-dispatch `unknown`); symlink/reparse-safe atomic `os.replace` on CAS/shim caches and `bench pr-ab` signal/exception worktree cleanup traps; `CampaignStore` immutable per-run shards + locked atomic index writes strictly inside `--campaign-dir` with `Never-Overwrite-Qualified`, Receipt Honesty, and `TimeoutError` propagation before `OSError`/`Exception`.
- `DEV-TOPOLOGY`: Declarative Ascend hardware presets (`knowledge/ascend_hardware_presets.json`), unified operator ABI registry (`data/ascend_op_abi_registry.json`, `mindie-op-abi-registry/3`), and standalone observed contracts (`observed_contracts/` + `knowledge/observed_contract_specs.json`) keep zero magic-number debt and zero reverse `mindie-sim` dependency; exact 3-state `mindie-model-structure/1` attribution, cross-rank clock alignment, dual-die single-chip fail-closed live clock probing, A2/A3 dual-Die/A5 (`DT` + `PR_9579/958b`) semantics, and fresh owning upstream repo (`vllm-ascend` / `cann-recipes-infer` / `MindIE-SD` / `ops-transformer` / `ops-nn` / `cann/catlass` / `fla-npu` / `flash-attn-npu` / `AscendC` / `Triton-Ascend`, etc.) operator classification.
- `DEV-BOUNDED-MEM`: Pure read-only streaming `ijson` (zero sidecar DBs) / SQLite I/O and disjoint-window PMU cache priming (`<= 512 MiB` peak RSS), cohesion-first module governance (`~1,800`-line soft guideline; cohesive modules `> 1,800` lines permitted with top-30-line 4-part headers, functions `<= 150` non-table lines or `[Cohesive-Pipeline]` with nesting depth `<= 6`, and zero artificial `*_helpers`/`*_mixin`/`*_part<N>` shards), `check_no_magic_numbers.py`, and Unix `LF` line endings.
